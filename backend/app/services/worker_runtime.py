from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import BackgroundJob, JobStatus, SingleflightRole, WorkflowRun
from app.db.session import SessionLocal
from app.services.agents.ci_debug_agent import CIDebugAgent
from app.services.fencing import build_ci_action_draft_fields, persist_fenced_job_outcome
from app.services.job_queue import FairJobQueue
from app.services.log_fingerprint import scrub_log_text
from app.services.object_storage import LogObjectStore, get_default_object_store
from app.services.rag.troubleshooting_retrieval import search_troubleshooting_db
from app.services.rsi.policy_store import resolve_runtime_policy
from app.services.rate_limiter import CircuitOpenError, UpstreamRateLimitError
from app.services.singleflight import (
    acquire_or_join_singleflight,
    complete_singleflight_leader_and_fanout,
    fail_singleflight_leader_and_release_followers,
)
from app.services.sse_stream import append_stream_event

logger = logging.getLogger(__name__)


class StatelessWorker:
    """Horizontally scalable async worker executing durable BackgroundJob tasks."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] = SessionLocal,
        worker_id: str | None = None,
        concurrency: int = 4,
        lease_ttl_seconds: float | None = None,
        heartbeat_interval_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
        per_repo_max_inflight: int | None = None,
        singleflight_enabled: bool | None = None,
        singleflight_window_seconds: int | None = None,
        object_store: LogObjectStore | None = None,
        ci_agent_factory: Callable[[], CIDebugAgent] = CIDebugAgent,
    ) -> None:
        self.session_factory = session_factory
        self.worker_id = worker_id or f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.concurrency = max(1, int(concurrency))
        self.lease_ttl_seconds = float(
            lease_ttl_seconds if lease_ttl_seconds is not None else settings.worker_lease_ttl_seconds
        )
        default_hb = min(
            float(
                heartbeat_interval_seconds
                if heartbeat_interval_seconds is not None
                else settings.worker_heartbeat_interval_seconds
            ),
            max(0.2, self.lease_ttl_seconds / 3.0),
        )
        self.heartbeat_interval_seconds = max(0.1, default_hb)
        self.poll_interval_seconds = max(
            0.02,
            float(poll_interval_seconds if poll_interval_seconds is not None else settings.worker_poll_interval_seconds),
        )
        self.singleflight_enabled = (
            settings.singleflight_enabled if singleflight_enabled is None else bool(singleflight_enabled)
        )
        self.singleflight_window_seconds = (
            settings.singleflight_window_seconds
            if singleflight_window_seconds is None
            else int(singleflight_window_seconds)
        )
        self.queue = FairJobQueue(per_repo_max_inflight=per_repo_max_inflight)
        self.object_store = object_store or get_default_object_store()
        self.ci_agent_factory = ci_agent_factory
        self._stop_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task[None]] = set()

    def stop(self) -> None:
        self._stop_event.set()

    async def run_forever(self) -> None:
        reaper_task = asyncio.create_task(self._reaper_loop())
        try:
            while not self._stop_event.is_set():
                if len(self._active_tasks) >= self.concurrency:
                    await asyncio.sleep(self.poll_interval_seconds)
                    continue

                claimed = await asyncio.to_thread(self._claim_one_sync)
                if claimed is None:
                    await asyncio.sleep(self.poll_interval_seconds)
                    continue

                task = asyncio.create_task(self._execute_claimed_job(claimed))
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)
        finally:
            reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reaper_task
            if self._active_tasks:
                await asyncio.gather(*list(self._active_tasks), return_exceptions=True)

    async def drain_once(self) -> int:
        processed = 0
        await asyncio.to_thread(self._reap_sync)
        while True:
            claimed = await asyncio.to_thread(self._claim_one_sync)
            if claimed is None:
                break
            await self._execute_claimed_job(claimed)
            processed += 1
        return processed

    def _claim_one_sync(self) -> uuid.UUID | None:
        with self.session_factory() as db:
            job = self.queue.claim_next_job(
                db,
                worker_id=self.worker_id,
                lease_ttl_seconds=self.lease_ttl_seconds,
            )
            return job.id if job is not None else None

    def _reap_sync(self) -> None:
        with self.session_factory() as db:
            self.queue.reclaim_expired_leases(db)

    async def _reaper_loop(self) -> None:
        interval = max(0.25, min(2.0, self.lease_ttl_seconds / 2.0))
        while not self._stop_event.is_set():
            try:
                await asyncio.to_thread(self._reap_sync)
            except Exception:
                logger.exception("Zombie lease reaper iteration failed")
            await asyncio.sleep(interval)

    async def _heartbeat_loop(self, job_id: uuid.UUID, lease_lost: asyncio.Event) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(self.heartbeat_interval_seconds)
            renewed = await asyncio.to_thread(self._renew_lease_sync, job_id)
            if not renewed:
                lease_lost.set()
                return

    def _renew_lease_sync(self, job_id: uuid.UUID) -> bool:
        with self.session_factory() as db:
            return self.queue.renew_lease(
                db,
                job_id=job_id,
                worker_id=self.worker_id,
                lease_ttl_seconds=self.lease_ttl_seconds,
            )

    async def _execute_claimed_job(self, job_id: uuid.UUID) -> None:
        lease_lost = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_loop(job_id, lease_lost))
        try:
            job_snapshot = await asyncio.to_thread(self._prepare_job_snapshot_sync, job_id)
            if job_snapshot is None:
                return

            if job_snapshot["job_type"] == "ci_failure_triage":
                await self._handle_ci_triage(job_snapshot, lease_lost)
            else:
                await self._handle_generic_job(job_snapshot)
        except (UpstreamRateLimitError, CircuitOpenError) as exc:
            await asyncio.to_thread(
                self._record_failure_sync,
                job_id,
                str(exc),
                exc.retry_after_seconds,
            )
        except Exception as exc:
            logger.exception("Worker %s failed executing job %s", self.worker_id, job_id)
            await asyncio.to_thread(self._record_failure_sync, job_id, str(exc), None)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    def _prepare_job_snapshot_sync(self, job_id: uuid.UUID) -> dict[str, Any] | None:
        with self.session_factory() as db:
            job = db.get(BackgroundJob, job_id)
            if job is None or job.status != JobStatus.RUNNING or job.worker_id != self.worker_id:
                return None
            append_stream_event(
                db,
                stream_key=f"job:{job.id}",
                event_type="job.started",
                payload={
                    "job_id": str(job.id),
                    "worker_id": self.worker_id,
                    "job_type": job.job_type,
                    "attempts": int(job.attempts),
                    "pr_number": job.pr_number,
                    "head_sha": job.head_sha,
                    "fencing_token": job.fencing_token,
                },
            )
            return {
                "job_id": job.id,
                "repo_id": job.repo_id,
                "job_type": job.job_type,
                "pr_number": job.pr_number,
                "head_sha": job.head_sha,
                "fencing_token": job.fencing_token,
                "workflow_run_id": job.workflow_run_id,
                "log_object_key": job.log_object_key,
                "payload_json": dict(job.payload_json or {}),
            }

    def _load_ci_log_sync(self, snapshot: dict[str, Any]) -> str:
        key = snapshot.get("log_object_key")
        if key:
            loaded = self.object_store.get_text(key)
            if loaded is not None:
                return loaded
        payload = snapshot.get("payload_json") or {}
        if payload.get("inline_logs_text"):
            return str(payload["inline_logs_text"])
        if payload.get("log_summary"):
            return str(payload["log_summary"])
        wf_id = snapshot.get("workflow_run_id")
        if wf_id is not None:
            with self.session_factory() as db:
                run = db.get(WorkflowRun, wf_id)
                if run and run.logs_text:
                    return run.logs_text
        return ""

    async def _handle_ci_triage(self, snapshot: dict[str, Any], lease_lost: asyncio.Event) -> None:
        job_id: uuid.UUID = snapshot["job_id"]
        raw_log = await asyncio.to_thread(self._load_ci_log_sync, snapshot)
        scrubbed = scrub_log_text(raw_log)
        payload = snapshot.get("payload_json") or {}
        create_draft = bool(payload.get("create_action_draft", False))

        sf_role = SingleflightRole.STANDALONE
        sf_group_id: uuid.UUID | None = None

        if self.singleflight_enabled:
            acq = await asyncio.to_thread(
                self._coordinate_singleflight_sync,
                job_id,
                snapshot.get("workflow_run_id"),
                scrubbed.fingerprint,
                scrubbed.canonical_signature,
            )
            if acq is None:
                return
            sf_group_id = acq.group_id
            if acq.role == "follower_wait":
                await asyncio.to_thread(
                    self._emit_event_sync,
                    job_id,
                    "job.singleflight_waiting",
                    {
                        "job_id": str(job_id),
                        "group_id": str(acq.group_id),
                        "error_fingerprint": scrubbed.fingerprint,
                    },
                )
                return
            if acq.role == "follower_cached" and acq.result_json is not None:
                await asyncio.to_thread(
                    self._finish_standalone_sync,
                    job_id,
                    acq.result_json,
                    acq.model_name,
                    create_draft,
                    "singleflight_cache",
                )
                return
            sf_role = SingleflightRole.LEADER
        else:
            await asyncio.to_thread(
                self._record_fingerprint_standalone_sync,
                job_id,
                snapshot.get("workflow_run_id"),
                scrubbed.fingerprint,
            )

        if lease_lost.is_set():
            if sf_role == SingleflightRole.LEADER and sf_group_id is not None:
                await asyncio.to_thread(self._release_aborted_leader_sync, sf_group_id)
            return

        agent = self.ci_agent_factory()
        workflow_name = str(payload.get("workflow_name") or "CI")
        retrieved_knowledge = await asyncio.to_thread(
            self._retrieve_troubleshooting_sync,
            snapshot["repo_id"],
            raw_log,
            workflow_name,
            snapshot.get("workflow_run_id"),
        )
        wf_input = {
            "id": str(snapshot.get("workflow_run_id") or job_id),
            "name": workflow_name,
            "status": "completed",
            "conclusion": str(payload.get("conclusion") or "failure"),
            "jobs": payload.get("jobs") or [],
            "logs_text": scrubbed.canonical_signature,
        }
        context: dict[str, Any] = {
            "repo_id": str(snapshot["repo_id"]),
            "error_fingerprint": scrubbed.fingerprint,
            "first_error": scrubbed.first_error_excerpt,
            "pr_number": snapshot.get("pr_number"),
            "head_sha": snapshot.get("head_sha"),
            "retrieved_knowledge": retrieved_knowledge,
        }
        if payload.get("verification_receipt") is not None:
            context["verification_receipt"] = payload["verification_receipt"]
        if isinstance(payload.get("verification_receipts"), list):
            context["verification_receipts"] = payload["verification_receipts"]
        result = await agent.run(wf_input, context, raise_on_rate_limit=True)
        result["error_fingerprint"] = scrubbed.fingerprint

        if lease_lost.is_set():
            if sf_role == SingleflightRole.LEADER and sf_group_id is not None:
                await asyncio.to_thread(self._release_aborted_leader_sync, sf_group_id)
            return

        if sf_role == SingleflightRole.LEADER and sf_group_id is not None:
            await asyncio.to_thread(
                self._finish_leader_and_fanout_sync,
                job_id,
                sf_group_id,
                result,
                agent.llm.model,
                create_draft,
            )
        else:
            await asyncio.to_thread(
                self._finish_standalone_sync,
                job_id,
                result,
                agent.llm.model,
                create_draft,
                "standalone",
            )

    def _retrieve_troubleshooting_sync(
        self,
        repo_id: uuid.UUID,
        raw_log: str,
        title: str,
        exclude_source_id: uuid.UUID | None = None,
    ) -> list[dict[str, Any]]:
        with self.session_factory() as db:
            _policy_row, _policy_source, runtime_policy = resolve_runtime_policy(
                db,
                repo_id=repo_id,
                routing_key=f"ci:{exclude_source_id or title}",
            )
            ret_cfg = runtime_policy.retrieval
            result = search_troubleshooting_db(
                db,
                repo_id,
                raw_log,
                title=title,
                mode=ret_cfg.mode,
                top_k=ret_cfg.top_k,
                stale_policy=ret_cfg.stale_policy,
                rrf_k=ret_cfg.rrf_k,
                rrf_weight_fingerprint=ret_cfg.rrf_weight_fingerprint,
                rrf_weight_bm25=ret_cfg.rrf_weight_bm25,
                rrf_weight_vector=ret_cfg.rrf_weight_vector,
                stale_score_multiplier=ret_cfg.stale_score_multiplier,
                fingerprint_match_bonus=ret_cfg.fingerprint_match_bonus,
                exclude_source_id=exclude_source_id,
            )
            return [hit.model_dump(mode="json") for hit in result.hits]

    def _release_aborted_leader_sync(self, group_id: uuid.UUID) -> None:
        with self.session_factory() as db:
            fail_singleflight_leader_and_release_followers(
                db,
                group_id=group_id,
                error_message=f"Leader worker {self.worker_id} lost lease before completion",
            )

    def _coordinate_singleflight_sync(
        self,
        job_id: uuid.UUID,
        workflow_run_id: uuid.UUID | None,
        fingerprint: str,
        canonical_signature: str,
    ):
        with self.session_factory() as db:
            job = db.get(BackgroundJob, job_id)
            if job is None or job.status != JobStatus.RUNNING or job.worker_id != self.worker_id:
                return None
            if workflow_run_id is not None:
                run = db.get(WorkflowRun, workflow_run_id)
                if run is not None:
                    run.error_fingerprint = fingerprint
            return acquire_or_join_singleflight(
                db,
                job=job,
                fingerprint=fingerprint,
                canonical_signature=canonical_signature,
                window_seconds=self.singleflight_window_seconds,
                worker_id=self.worker_id,
            )

    def _record_fingerprint_standalone_sync(
        self,
        job_id: uuid.UUID,
        workflow_run_id: uuid.UUID | None,
        fingerprint: str,
    ) -> None:
        with self.session_factory() as db:
            job = db.get(BackgroundJob, job_id)
            if job is not None:
                job.error_fingerprint = fingerprint
                job.singleflight_role = SingleflightRole.STANDALONE
            if workflow_run_id is not None:
                run = db.get(WorkflowRun, workflow_run_id)
                if run is not None:
                    run.error_fingerprint = fingerprint
            db.commit()

    def _finish_leader_and_fanout_sync(
        self,
        job_id: uuid.UUID,
        group_id: uuid.UUID,
        result: dict[str, Any],
        model_name: str | None,
        create_draft: bool,
    ) -> None:
        with self.session_factory() as db:
            leader = db.get(BackgroundJob, job_id)
            if leader is None:
                return
            complete_singleflight_leader_and_fanout(
                db,
                leader_job=leader,
                group_id=group_id,
                result_json=result,
                model_name=model_name,
                create_draft=create_draft,
                leader_worker_id=self.worker_id,
            )

    def _finish_standalone_sync(
        self,
        job_id: uuid.UUID,
        result: dict[str, Any],
        model_name: str | None,
        create_draft: bool,
        mode: str,
    ) -> None:
        with self.session_factory() as db:
            job = db.get(BackgroundJob, job_id)
            if job is None:
                return
            draft_title, draft_content = build_ci_action_draft_fields(job, result)
            persist_fenced_job_outcome(
                db,
                job=job,
                result_json=result,
                model_name=model_name,
                create_draft=create_draft,
                draft_title=draft_title,
                draft_content=draft_content,
                expected_worker_id=self.worker_id,
            )

    async def _handle_generic_job(self, snapshot: dict[str, Any]) -> None:
        job_id: uuid.UUID = snapshot["job_id"]
        result = {
            "job_type": snapshot["job_type"],
            "pr_number": snapshot.get("pr_number"),
            "head_sha": snapshot.get("head_sha"),
            "status": "processed",
        }
        await asyncio.to_thread(
            self._finish_standalone_sync,
            job_id,
            result,
            None,
            False,
            "generic",
        )

    def _emit_event_sync(self, job_id: uuid.UUID, event_type: str, payload: dict[str, Any]) -> None:
        with self.session_factory() as db:
            append_stream_event(db, stream_key=f"job:{job_id}", event_type=event_type, payload=payload)

    def _record_failure_sync(self, job_id: uuid.UUID, error_message: str, retry_after: float | None) -> None:
        with self.session_factory() as db:
            self.queue.handle_job_failure(
                db,
                job_id=job_id,
                worker_id=self.worker_id,
                error_message=error_message,
                retry_after_seconds=retry_after,
            )
