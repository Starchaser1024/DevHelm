from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.ci import _build_ci_analysis_context
from app.api.routes.pull_requests import _build_pr_analysis_context
from app.db.models import (
    BackgroundJob,
    Base,
    Document,
    JobStatus,
    PRFile,
    PullRequest,
    Repository,
    WorkflowRun,
)
from app.db.session import configure_sqlite_engine
from app.services.agents.ci_debug_agent import CIDebugAgent
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.log_fingerprint import scrub_log_text
from app.services.pr_acceptance import ingest_pr_acceptance_report
from app.services.rag.indexing import index_repository_documents
from app.services.worker_runtime import StatelessWorker


class _NoopLLM:
    model = "noop-test"

    async def chat_json(self, system_prompt: str, user_payload: dict) -> dict:
        return {}


def test_indexing_writes_error_fingerprint_and_ci_route_populates_troubleshooting_knowledge() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        repo = Repository(owner="acme", name="svc", full_name="acme/svc")
        db.add(repo)
        db.flush()

        sig = "ERROR RuntimeError: Redis WATCH transaction aborted during channel upsert"
        wf_past = WorkflowRun(
            repo_id=repo.id,
            github_run_id=101,
            name="backend-tests",
            status="completed",
            conclusion="failure",
            logs_text=f"2026-12-01T10:00:00Z {sig}",
        )
        db.add(wf_past)
        db.flush()

        count = index_repository_documents(db, repo.id, generate_embeddings=False, sync_vector_store=False)
        assert count >= 1
        db.commit()

        indexed_wf = (
            db.query(Document)
            .filter(Document.repo_id == repo.id, Document.source_type == "workflow_run")
            .first()
        )
        assert indexed_wf is not None
        assert indexed_wf.meta["error_fingerprint"] == scrub_log_text(sig).fingerprint

        db.add(
            Document(
                repo_id=repo.id,
                source_type="project_doc",
                source_id=uuid.uuid4(),
                title="Stale Redis note",
                content=sig,
                meta={"stale": True, "error_fingerprint": scrub_log_text(sig).fingerprint},
            )
        )
        wf_new = WorkflowRun(
            repo_id=repo.id,
            github_run_id=102,
            name="backend-tests",
            status="completed",
            conclusion="failure",
            logs_text=f"2026-12-01T11:00:00Z {sig}",
        )
        db.add(wf_new)
        db.commit()

        _query, context, counts = _build_ci_analysis_context(db, wf_new)
        assert counts["troubleshooting_knowledge"] >= 1
        assert context["error_fingerprint"] == scrub_log_text(sig).fingerprint
        assert context["retrieved_knowledge"]
        assert all(not item["stale"] for item in context["retrieved_knowledge"])
        assert context["retrieved_knowledge"][0]["fingerprint_match"] is True
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_worker_ci_triage_injects_retrieved_knowledge_from_db(tmp_path: Path) -> None:
    db_file = tmp_path / "worker_wiring.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    captured_context: dict = {}

    class _CapturingCIAgent(CIDebugAgent):
        def __init__(self) -> None:
            super().__init__(llm=_NoopLLM())  # type: ignore[arg-type]

        async def run(self, input_data: dict, context: dict, *, raise_on_rate_limit: bool = False) -> dict:
            captured_context.update(context)
            return await super().run(input_data, context, raise_on_rate_limit=raise_on_rate_limit)

    try:
        sig = "ERROR AssertionError: wave64 ballot mask truncated to 32-bit"
        with session_factory() as db:
            repo = Repository(owner="acme", name="gpu", full_name="acme/gpu")
            db.add(repo)
            db.flush()
            db.add(
                Document(
                    repo_id=repo.id,
                    source_type="knowledge_file",
                    source_id=uuid.uuid4(),
                    title="ROCm Wave-64 ballot playbook",
                    content="Use uint64_t masks for 64-lane ROCm ballots.",
                    meta={"error_fingerprint": scrub_log_text(sig).fingerprint, "stale": False},
                )
            )
            job = BackgroundJob(
                repo_id=repo.id,
                job_type="ci_failure_triage",
                status=JobStatus.QUEUED,
                payload_json={"workflow_name": "rocm-ci", "inline_logs_text": f"2026-12-01T12:00:00Z {sig}"},
            )
            db.add(job)
            db.commit()

        worker = StatelessWorker(
            session_factory=session_factory,
            singleflight_enabled=False,
            ci_agent_factory=_CapturingCIAgent,
        )
        processed = await worker.drain_once()
        assert processed == 1
        assert captured_context.get("retrieved_knowledge")
        assert captured_context["retrieved_knowledge"][0]["title"] == "ROCm Wave-64 ballot playbook"
        assert captured_context["retrieved_knowledge"][0]["fingerprint_match"] is True
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_pr_route_context_attaches_adapted_verification_receipt_without_duplicate_findings() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        repo = Repository(owner="acme", name="api", full_name="acme/api")
        db.add(repo)
        db.flush()
        pr = PullRequest(
            repo_id=repo.id,
            github_pr_id=77,
            number=77,
            title="Update orders endpoint",
            body="Adjust response mapping.",
            state="open",
            author="dev",
            base_branch="main",
            head_branch="fix/orders",
        )
        db.add(pr)
        db.flush()
        db.add(
            PRFile(
                pr_id=pr.id,
                filename="backend/app/services/orders.py",
                status="modified",
                additions=3,
                deletions=1,
                patch="@@ -1,2 +1,4 @@\n+return order\n",
            )
        )
        db.commit()

        report_payload = {
            "report_version": 1,
            "generated_at": "2026-12-01T10:00:00+08:00",
            "task": {
                "id": 3,
                "name": "Orders HTTP behavioral check",
                "requirement": "Return 403 for cross-tenant read",
                "baseline_url": "http://127.0.0.1:18001",
                "candidate_url": "http://127.0.0.1:18002",
            },
            "rule_version": {"id": 1, "version": 1, "status": "confirmed", "note": "v1"},
            "run": {"id": 4, "status": "completed", "started_at": "2026-12-01T10:00:00+08:00"},
            "summary": {"headline": "1 regression", "total_checks": 1, "executed_checks": 1},
            "checks": [
                {
                    "id": "tenant-acl",
                    "name": "Cross-tenant GET returns 403",
                    "category": "existing_behavior",
                    "classification": {"code": "regression", "label": "回归", "reason": "403 -> 200"},
                    "diff_summary": "HTTP 403 -> HTTP 200",
                }
            ],
        }
        ingest_pr_acceptance_report(db, pr, report_payload)

        _query, context, counts = _build_pr_analysis_context(db, pr)
        assert counts["verification_receipts"] == 1
        assert len(context["verification_receipts"]) == 1
        assert context["verification_receipts"][0]["verifier_kind"] == "http_behavioral"

        review = await PRReviewAgent(llm=_NoopLLM()).run(
            {
                "number": pr.number,
                "state": pr.state,
                "author": pr.author,
                "title": pr.title,
                "body": pr.body,
                "files": [{"filename": f.filename, "additions": f.additions, "deletions": f.deletions, "patch": f.patch} for f in pr.files],
                "comments": [],
            },
            context,
        )
        acceptance_findings = [f for f in review["blocking_findings"] if f["finding_id"] == "acceptance-tenant-acl"]
        assert len(acceptance_findings) == 1
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_ci_route_and_worker_exclude_self_workflow_run_and_cap_multichunk_flooding(tmp_path: Path) -> None:
    db_file = tmp_path / "self_exclude.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    captured_context: dict = {}

    class _CapturingCIAgent(CIDebugAgent):
        def __init__(self) -> None:
            super().__init__(llm=_NoopLLM())  # type: ignore[arg-type]

        async def run(self, input_data: dict, context: dict, *, raise_on_rate_limit: bool = False) -> dict:
            captured_context.update(context)
            return await super().run(input_data, context, raise_on_rate_limit=raise_on_rate_limit)

    sig = "ERROR AssertionError: Redis WATCH transaction aborted during upsert_channel"
    long_log = ("INFO runner build step ok\n" * 1600) + f"2026-12-01T10:00:00Z {sig}\n"
    assert len(long_log) > 36000

    try:
        with session_factory() as db:
            repo = Repository(owner="acme", name="storage", full_name="acme/storage")
            db.add(repo)
            db.flush()

            db.add(
                Document(
                    repo_id=repo.id,
                    source_type="knowledge_file",
                    source_id=uuid.uuid4(),
                    title="Redis WATCH/MULTI/EXEC troubleshooting playbook",
                    content="Wrap upsert_channel in Redis WATCH/MULTI/EXEC transaction to prevent dual claim.",
                    meta={"error_fingerprint": scrub_log_text(sig).fingerprint, "stale": False},
                )
            )
            wf_past = WorkflowRun(
                repo_id=repo.id,
                github_run_id=201,
                name="past-redis-ci",
                status="completed",
                conclusion="failure",
                logs_text=long_log,
            )
            wf_new = WorkflowRun(
                repo_id=repo.id,
                github_run_id=202,
                name="current-redis-ci",
                status="completed",
                conclusion="failure",
                logs_text=long_log,
            )
            db.add_all([wf_past, wf_new])
            db.flush()

            # Index AFTER inserting wf_new so wf_new itself has 5+ chunks in documents table.
            index_repository_documents(db, repo.id, generate_embeddings=False, sync_vector_store=False)
            db.commit()

            wf_new_chunks = (
                db.query(Document)
                .filter(Document.repo_id == repo.id, Document.source_id == wf_new.id)
                .count()
            )
            assert wf_new_chunks >= 5

            _query, route_context, _counts = _build_ci_analysis_context(db, wf_new)
            route_hits = route_context["retrieved_knowledge"]
            assert route_hits
            assert all(hit["metadata"].get("source_id") != str(wf_new.id) for hit in route_hits)
            assert sum(1 for hit in route_hits if hit["metadata"].get("source_id") == str(wf_past.id)) <= 1
            assert any(hit["title"] == "Redis WATCH/MULTI/EXEC troubleshooting playbook" for hit in route_hits)

            job = BackgroundJob(
                repo_id=repo.id,
                workflow_run_id=wf_new.id,
                job_type="ci_failure_triage",
                status=JobStatus.QUEUED,
                payload_json={"workflow_name": wf_new.name, "inline_logs_text": long_log},
            )
            db.add(job)
            db.commit()
            wf_new_id_str = str(wf_new.id)
            wf_past_id_str = str(wf_past.id)

        worker = StatelessWorker(
            session_factory=session_factory,
            singleflight_enabled=False,
            ci_agent_factory=_CapturingCIAgent,
        )
        assert await worker.drain_once() == 1
        worker_hits = captured_context.get("retrieved_knowledge") or []
        assert worker_hits
        assert all(hit["metadata"].get("source_id") != wf_new_id_str for hit in worker_hits)
        assert sum(1 for hit in worker_hits if hit["metadata"].get("source_id") == wf_past_id_str) <= 1
        assert any(hit["title"] == "Redis WATCH/MULTI/EXEC troubleshooting playbook" for hit in worker_hits)
    finally:
        engine.dispose()
