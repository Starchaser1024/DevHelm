from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from pydantic import BaseModel, Field

from app.services.rag.rerank import StalePolicy
from app.services.rag.troubleshooting_retrieval import (
    ALL_RETRIEVAL_MODES,
    TroubleshootingDocument,
    TroubleshootingQuery,
    TroubleshootingRetrievalMode,
    TroubleshootingRetriever,
)


class RecallAblationCase(BaseModel):
    query: TroubleshootingQuery
    relevant_doc_ids: list[str] = Field(min_length=1)


class ModeAblationMetrics(BaseModel):
    mode: TroubleshootingRetrievalMode
    case_count: int
    recall_at_1: float
    recall_at_3: float
    recall_at_5: float
    mrr: float
    stale_at_5_rate: float
    avg_raw_tokens: float
    avg_effective_tokens: float
    token_reduction_rate: float
    token_compression_ratio: float
    p95_latency_ms: float


class RecallAblationReport(BaseModel):
    corpus_size: int
    excluded_non_rag_sources: int
    case_count: int
    top_k: int
    stale_policy: StalePolicy
    modes: list[ModeAblationMetrics]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[index], 3)


def run_recall_ablation(
    corpus: Sequence[TroubleshootingDocument],
    cases: Sequence[RecallAblationCase],
    *,
    modes: Sequence[TroubleshootingRetrievalMode] = ALL_RETRIEVAL_MODES,
    top_k: int = 5,
    stale_policy: StalePolicy = "filter",
    embed_fn: Callable[[str], list[float]] | None = None,
) -> RecallAblationReport:
    retriever = TroubleshootingRetriever(corpus, embed_fn=embed_fn)
    mode_results: list[ModeAblationMetrics] = []

    for mode in modes:
        hits_at_1 = 0
        hits_at_3 = 0
        hits_at_5 = 0
        mrr_sum = 0.0
        stale_slots = 0
        total_slots = 0
        raw_tokens_sum = 0
        effective_tokens_sum = 0
        latencies_ms: list[float] = []

        for case in cases:
            relevant = set(case.relevant_doc_ids)
            query = case.query.model_copy(update={"top_k": max(top_k, 5)})
            started = time.perf_counter()
            result = retriever.search(query, mode=mode, stale_policy=stale_policy)
            latencies_ms.append((time.perf_counter() - started) * 1000.0)

            raw_tokens_sum += result.raw_tokens
            effective_tokens_sum += result.effective_query_tokens

            top_ids = [hit.doc_id for hit in result.hits[: max(top_k, 5)]]
            if any(doc_id in relevant for doc_id in top_ids[:1]):
                hits_at_1 += 1
            if any(doc_id in relevant for doc_id in top_ids[:3]):
                hits_at_3 += 1
            if any(doc_id in relevant for doc_id in top_ids[:5]):
                hits_at_5 += 1

            reciprocal_rank = 0.0
            for idx, doc_id in enumerate(top_ids, start=1):
                if doc_id in relevant:
                    reciprocal_rank = 1.0 / idx
                    break
            mrr_sum += reciprocal_rank

            top5_hits = result.hits[:5]
            stale_slots += sum(1 for hit in top5_hits if hit.stale)
            total_slots += len(top5_hits)

        count = len(cases)
        avg_raw = round(raw_tokens_sum / count, 2) if count else 0.0
        avg_eff = round(effective_tokens_sum / count, 2) if count else 0.0
        compression_ratio = round(avg_eff / avg_raw, 4) if avg_raw > 0 else 1.0
        reduction_rate = round(max(0.0, 1.0 - compression_ratio), 4) if avg_raw > 0 else 0.0

        mode_results.append(
            ModeAblationMetrics(
                mode=mode,
                case_count=count,
                recall_at_1=round(hits_at_1 / count, 4) if count else 0.0,
                recall_at_3=round(hits_at_3 / count, 4) if count else 0.0,
                recall_at_5=round(hits_at_5 / count, 4) if count else 0.0,
                mrr=round(mrr_sum / count, 4) if count else 0.0,
                stale_at_5_rate=round(stale_slots / total_slots, 4) if total_slots else 0.0,
                avg_raw_tokens=avg_raw,
                avg_effective_tokens=avg_eff,
                token_reduction_rate=reduction_rate,
                token_compression_ratio=compression_ratio,
                p95_latency_ms=_percentile(latencies_ms, 95.0),
            )
        )

    return RecallAblationReport(
        corpus_size=len(corpus) - retriever.excluded_non_rag_sources,
        excluded_non_rag_sources=retriever.excluded_non_rag_sources,
        case_count=len(cases),
        top_k=top_k,
        stale_policy=stale_policy,
        modes=mode_results,
    )


def format_ablation_table(report: RecallAblationReport) -> str:
    headers = [
        "mode",
        "recall@1",
        "recall@3",
        "recall@5",
        "mrr",
        "stale@5",
        "raw_tok",
        "eff_tok",
        "tok_reduc",
        "p95_ms",
    ]
    rows: list[list[str]] = []
    for item in report.modes:
        rows.append(
            [
                item.mode,
                f"{item.recall_at_1:.4f}",
                f"{item.recall_at_3:.4f}",
                f"{item.recall_at_5:.4f}",
                f"{item.mrr:.4f}",
                f"{item.stale_at_5_rate:.4f}",
                f"{item.avg_raw_tokens:.1f}",
                f"{item.avg_effective_tokens:.1f}",
                f"{item.token_reduction_rate * 100:.1f}%",
                f"{item.p95_latency_ms:.2f}",
            ]
        )
    widths = [max(len(headers[col]), *(len(row[col]) for row in rows)) for col in range(len(headers))] if rows else [len(h) for h in headers]
    header_line = "  ".join(headers[col].ljust(widths[col]) for col in range(len(headers)))
    sep_line = "  ".join("-" * widths[col] for col in range(len(headers)))
    body_lines = [
        "  ".join(row[col].ljust(widths[col]) for col in range(len(headers)))
        for row in rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])
