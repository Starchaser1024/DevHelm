from __future__ import annotations

import uuid

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base, Document, Repository
from app.services.evals.recall_ablation import (
    RecallAblationCase,
    format_ablation_table,
    run_recall_ablation,
)
from app.services.log_fingerprint import scrub_log_text
from app.services.rag.rerank import is_stale_document, rerank_documents
from app.services.rag.troubleshooting_retrieval import (
    TroubleshootingDocument,
    TroubleshootingQuery,
    TroubleshootingRetriever,
    search_troubleshooting_db,
)


def _noisy_log(error_block: str, *, noise_repeats: int = 18) -> str:
    noise_lines = [
        f"\x1b[32m2026-12-01T12:00:{idx:02d}.123Z\x1b[0m [pid {10000 + idx}] "
        f"/runner/_work/org/repo/build step {idx} elapsed 0.{idx:02d}s uuid=550e8400-e29b-41d4-a716-4466554400{idx:02d}"
        for idx in range(noise_repeats)
    ]
    return "\n".join([*noise_lines, error_block])


def test_troubleshooting_retriever_excludes_live_source_code_boundary() -> None:
    corpus = [
        TroubleshootingDocument(
            doc_id="kb-1",
            title="Redis channel lock race postmortem",
            content="Use Redis WATCH/MULTI/EXEC when claiming bot_id ownership.",
            source_type="knowledge_file",
        ),
        TroubleshootingDocument(
            doc_id="live-src-1",
            title="storage/redis_store.py",
            content="def upsert_channel(bot_id): WATCH MULTI EXEC",
            source_type="workspace_file",
        ),
    ]
    retriever = TroubleshootingRetriever(corpus)
    result = retriever.search(
        TroubleshootingQuery(query_id="q1", raw_log="ERROR Redis upsert_channel duplicate bot_id"),
        mode="hybrid_rerank",
    )

    assert retriever.excluded_non_rag_sources == 1
    assert result.excluded_non_rag_sources == 1
    assert [hit.doc_id for hit in result.hits] == ["kb-1"]


def test_ablation_modes_show_fingerprint_rrf_rerank_and_stale_filtering() -> None:
    sig_oom = "ERROR RuntimeError: CUDA out of memory during kv cache block allocation"
    fp_oom = scrub_log_text(sig_oom).fingerprint

    sig_redis = "ERROR AssertionError: duplicate bot_id accepted during concurrent Redis upsert"
    fp_redis = scrub_log_text(sig_redis).fingerprint

    corpus = [
        TroubleshootingDocument(
            doc_id="doc-oom-stale",
            title="Legacy CUDA OOM runbook (deprecated)",
            content="RuntimeError CUDA out of memory during kv cache block allocation. Increase swap.",
            source_type="project_doc",
            error_signature=sig_oom,
            stale=True,
            superseded_by="doc-oom-fresh",
        ),
        TroubleshootingDocument(
            doc_id="doc-oom-fresh",
            title="KV cache allocation OOM mitigation",
            content="Fix page-table reservation cap to avoid allocation exhaustion.",
            source_type="knowledge_file",
            error_fingerprint=fp_oom,
            stale=False,
        ),
        TroubleshootingDocument(
            doc_id="doc-redis-fresh",
            title="Redis upsert concurrency arbitration",
            content="Wrap upsert_channel in Redis WATCH/MULTI/EXEC transaction to prevent dual claim.",
            source_type="issue",
            error_fingerprint=fp_redis,
            stale=False,
        ),
        TroubleshootingDocument(
            doc_id="doc-noise-runner",
            title="Generic CI runner step timings",
            content="runner work org repo build step elapsed uuid pid stdout flush log",
            source_type="workflow_run",
            stale=False,
        ),
    ]

    cases = [
        RecallAblationCase(
            query=TroubleshootingQuery(
                query_id="case-oom",
                title="CI kv cache allocation failure",
                raw_log=_noisy_log(f"2026-12-01T12:01:02Z {sig_oom}"),
            ),
            relevant_doc_ids=["doc-oom-fresh"],
        ),
        RecallAblationCase(
            query=TroubleshootingQuery(
                query_id="case-redis",
                title="Redis concurrent channel registration",
                raw_log=_noisy_log(f"2026-12-01T12:02:02Z {sig_redis}"),
            ),
            relevant_doc_ids=["doc-redis-fresh"],
        ),
    ]

    report = run_recall_ablation(corpus, cases, top_k=5, stale_policy="filter")
    by_mode = {item.mode: item for item in report.modes}

    assert by_mode["scrubbed_bm25"].token_reduction_rate > 0.5
    assert by_mode["hybrid_rerank"].recall_at_1 == 1.0
    assert by_mode["hybrid_rerank"].mrr == 1.0
    assert by_mode["hybrid_rerank"].stale_at_5_rate == 0.0
    assert by_mode["hybrid_rerank"].mrr >= by_mode["raw_bm25"].mrr

    table = format_ablation_table(report)
    assert "raw_bm25" in table
    assert "hybrid_rerank" in table
    assert "\x1b[" not in table


def test_rerank_downweights_stale_documents_when_policy_is_downweight() -> None:
    candidates = [
        {
            "id": "stale-doc",
            "title": "Outdated auth runbook",
            "snippet": "ExpiredSignatureError token refresh",
            "score": 0.95,
            "keyword_score": 0.95,
            "vector_score": 0.95,
            "metadata": {"stale": True},
        },
        {
            "id": "fresh-doc",
            "title": "Current auth runbook",
            "snippet": "ExpiredSignatureError token refresh",
            "score": 0.75,
            "keyword_score": 0.75,
            "vector_score": 0.75,
            "metadata": {"stale": False},
        },
    ]

    ranked = rerank_documents("ExpiredSignatureError token refresh", candidates, limit=2, stale_policy="downweight")
    assert ranked[0]["id"] == "fresh-doc"
    assert ranked[1]["id"] == "stale-doc"
    assert ranked[1]["stale_penalized"] is True
    assert is_stale_document({"superseded_by": "doc-2"}) is True


def test_search_troubleshooting_db_respects_source_policy_and_fingerprint() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        repo = Repository(owner="acme", name="svc", full_name=f"acme/svc-{uuid.uuid4().hex[:6]}")
        db.add(repo)
        db.flush()

        sig = "ERROR TypeError: cannot serialize datetime object in trace payload"
        fp = scrub_log_text(sig).fingerprint
        db.add_all(
            [
                Document(
                    repo_id=repo.id,
                    source_type="issue",
                    source_id=uuid.uuid4(),
                    title="Trace serialization fallback",
                    content="Serialize non-JSON tool outputs safely with default=str.",
                    meta={"error_fingerprint": fp, "stale": False},
                ),
                Document(
                    repo_id=repo.id,
                    source_type="workspace_file",
                    source_id=uuid.uuid4(),
                    title="live_code.py",
                    content=sig,
                    meta={},
                ),
            ]
        )
        db.commit()

        result = search_troubleshooting_db(db, repo.id, f"2026-12-01T00:00:01Z {sig}", mode="hybrid_rerank")
        assert result.hits
        assert result.hits[0].title == "Trace serialization fallback"
        assert result.hits[0].fingerprint_match is True
        assert all(hit.source_type != "workspace_file" for hit in result.hits)
    finally:
        db.close()
        engine.dispose()


def test_multiline_error_log_still_matches_single_line_signature_fingerprint() -> None:
    sig = "ERROR RuntimeError: shift exponent 32 is too large for 32-bit type"
    fp = scrub_log_text(sig).fingerprint
    retriever = TroubleshootingRetriever(
        [
            TroubleshootingDocument(
                doc_id="kb-shift",
                title="Avoid 32-bit shift UB",
                content="Use 64-bit masks when shift width can reach 32.",
                source_type="knowledge_file",
                error_fingerprint=fp,
            )
        ]
    )
    multiline_log = "\n".join(
        [
            f"2026-12-01T10:00:00Z {sig}",
            '2026-12-01T10:00:01Z File "kernel.cu", line 99: failed compile check',
        ]
    )
    result = retriever.search(
        TroubleshootingQuery(query_id="multiline", raw_log=multiline_log),
        mode="hybrid_rrf",
    )
    assert result.hits
    assert result.hits[0].doc_id == "kb-shift"
    assert result.hits[0].fingerprint_match is True
    assert "fingerprint" in result.hits[0].channels


def test_rerank_filter_policy_returns_empty_when_all_candidates_are_stale() -> None:
    stale_only = [
        {
            "id": "stale-1",
            "title": "Outdated doc",
            "snippet": "ExpiredSignatureError token refresh",
            "score": 0.96,
            "keyword_score": 0.96,
            "vector_score": 0.96,
            "metadata": {"stale": True},
        }
    ]
    assert rerank_documents("ExpiredSignatureError", stale_only, limit=5, stale_policy="filter") == []


def test_search_troubleshooting_db_handles_whitespace_only_title_and_content() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        repo = Repository(owner="acme", name="svc", full_name=f"acme/ws-{uuid.uuid4().hex[:6]}")
        db.add(repo)
        db.flush()
        db.add_all(
            [
                Document(
                    repo_id=repo.id,
                    source_type="issue",
                    source_id=uuid.uuid4(),
                    title="   ",
                    content="   \n\t  ",
                    meta={},
                ),
                Document(
                    repo_id=repo.id,
                    source_type="issue",
                    source_id=uuid.uuid4(),
                    title="Valid Redis issue",
                    content="Redis WATCH transaction failure",
                    meta={},
                ),
            ]
        )
        db.commit()
        result = search_troubleshooting_db(db, repo.id, "ERROR Redis WATCH transaction failure", mode="hybrid_rerank")
        assert result.hits
        assert result.hits[0].title == "Valid Redis issue"
    finally:
        db.close()
        engine.dispose()
