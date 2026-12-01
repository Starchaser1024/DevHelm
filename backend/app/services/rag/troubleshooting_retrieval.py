from __future__ import annotations

import hashlib
import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.db.models import Document
from app.services.context_compression import estimate_tokens
from app.services.log_fingerprint import ScrubbedLogResult, scrub_log_text
from app.services.rag.embeddings import deterministic_embedding
from app.services.rag.rerank import (
    FINGERPRINT_MATCH_BONUS,
    STALE_SCORE_MULTIPLIER,
    StalePolicy,
    is_stale_document,
    rerank_documents,
)
from app.services.rag.source_policy import RAG_SOURCE_TYPES, is_searchable_source

TroubleshootingRetrievalMode = Literal[
    "raw_bm25",
    "scrubbed_bm25",
    "hybrid_rrf",
    "hybrid_rerank",
]

ALL_RETRIEVAL_MODES: tuple[TroubleshootingRetrievalMode, ...] = (
    "raw_bm25",
    "scrubbed_bm25",
    "hybrid_rrf",
    "hybrid_rerank",
)

BM25_K1 = 1.5
BM25_B = 0.75
RRF_K = 60.0
RRF_WEIGHT_FINGERPRINT = 2.4
RRF_WEIGHT_BM25 = 1.0
RRF_WEIGHT_VECTOR = 1.0

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_\-./:]+|[\u4e00-\u9fff]+")
_SUBTOKEN_RE = re.compile(r"[a-z0-9]+")


def tokenize_troubleshooting_text(text: str) -> list[str]:
    if not text:
        return []
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        if "\u4e00" <= raw[0] <= "\u9fff":
            tokens.extend(raw)
            tokens.extend(raw[idx : idx + 2] for idx in range(max(0, len(raw) - 1)))
            continue
        lowered = raw.lower()
        tokens.append(lowered)
        camel_split = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", raw).lower()
        subtokens = _SUBTOKEN_RE.findall(camel_split)
        if len(subtokens) > 1:
            tokens.extend(sub for sub in subtokens if len(sub) >= 2)
    return tokens


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right:
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    denom = left_norm * right_norm
    return numerator / denom if denom > 0.0 else 0.0


class TroubleshootingDocument(BaseModel):
    doc_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    content: str = Field(min_length=1)
    source_type: str = "knowledge_file"
    path: str | None = None
    labels: list[str] = Field(default_factory=list)
    error_fingerprint: str | None = None
    error_signature: str | None = None
    stale: bool = False
    superseded_by: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("doc_id", "title", "content", "source_type")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field must not be blank")
        return cleaned

    def resolved_metadata(self) -> dict[str, Any]:
        meta = dict(self.metadata)
        if self.path and "path" not in meta:
            meta["path"] = self.path
        if self.labels and "labels" not in meta:
            meta["labels"] = list(self.labels)
        if self.updated_at and "updated_at" not in meta:
            meta["updated_at"] = self.updated_at
        if self.stale:
            meta["stale"] = True
        if self.superseded_by:
            meta["superseded_by"] = self.superseded_by
        fp = self.effective_fingerprint()
        if fp:
            meta["error_fingerprint"] = fp
        return meta

    def effective_fingerprint(self) -> str | None:
        if self.error_fingerprint and self.error_fingerprint.strip():
            return self.error_fingerprint.strip().lower()
        meta_fp = str(self.metadata.get("error_fingerprint") or "").strip().lower()
        if meta_fp:
            return meta_fp
        if self.error_signature and self.error_signature.strip():
            return scrub_log_text(self.error_signature).fingerprint
        return None


class TroubleshootingQuery(BaseModel):
    query_id: str = Field(min_length=1)
    raw_log: str = ""
    title: str = ""
    changed_files: list[str] = Field(default_factory=list)
    top_k: int = Field(default=5, ge=1, le=50)


class TroubleshootingHit(BaseModel):
    doc_id: str
    title: str
    source_type: str
    score: float
    rank: int
    stale: bool = False
    fingerprint_match: bool = False
    channels: list[str] = Field(default_factory=list)
    snippet: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    rank_reason: str | None = None


class TroubleshootingSearchResult(BaseModel):
    query_id: str
    mode: TroubleshootingRetrievalMode
    query_fingerprint: str
    raw_tokens: int
    effective_query_tokens: int
    token_reduction_rate: float
    token_compression_ratio: float
    excluded_non_rag_sources: int = 0
    hits: list[TroubleshootingHit] = Field(default_factory=list)
    trace: dict[str, Any] = Field(default_factory=dict)


class _IndexedDoc:
    __slots__ = (
        "doc",
        "meta",
        "stale",
        "fingerprint",
        "field_counters",
        "document_length",
        "embedding",
    )

    def __init__(
        self,
        doc: TroubleshootingDocument,
        *,
        embed_fn: Callable[[str], list[float]],
    ) -> None:
        self.doc = doc
        self.meta = doc.resolved_metadata()
        self.stale = is_stale_document(self.meta)
        self.fingerprint = doc.effective_fingerprint()
        field_tokens = {
            "title": tokenize_troubleshooting_text(doc.title),
            "path": tokenize_troubleshooting_text(str(self.meta.get("path") or "")),
            "labels": tokenize_troubleshooting_text(" ".join(str(x) for x in self.meta.get("labels") or [])),
            "signature": tokenize_troubleshooting_text(doc.error_signature or ""),
            "content": tokenize_troubleshooting_text(doc.content),
        }
        self.field_counters = {field: Counter(toks) for field, toks in field_tokens.items()}
        self.document_length = max(1, sum(len(toks) for toks in field_tokens.values()))
        embed_input = "\n".join(
            part
            for part in (
                doc.title,
                str(self.meta.get("path") or ""),
                doc.error_signature or "",
                doc.content[:2000],
            )
            if part
        )
        self.embedding = embed_fn(embed_input)


class TroubleshootingRetriever:
    """In-memory deterministic retriever enforcing RAG source boundaries across ablation modes."""

    FIELD_WEIGHTS: dict[str, float] = {
        "title": 3.5,
        "path": 2.5,
        "labels": 2.0,
        "signature": 4.0,
        "content": 1.0,
    }

    def __init__(
        self,
        documents: Sequence[TroubleshootingDocument],
        *,
        embed_fn: Callable[[str], list[float]] | None = None,
    ) -> None:
        self._embed_fn = embed_fn or (lambda text: deterministic_embedding(text, dimensions=128))
        self._indexed: list[_IndexedDoc] = []
        self.excluded_non_rag_sources = 0

        for doc in documents:
            # Live source files stay on workspace lexical tools and never enter the RAG index.
            if not is_searchable_source(doc.source_type):
                self.excluded_non_rag_sources += 1
                continue
            self._indexed.append(_IndexedDoc(doc, embed_fn=self._embed_fn))

        self._doc_freq: Counter[str] = Counter()
        total_len = 0
        for row in self._indexed:
            total_len += row.document_length
            doc_terms: set[str] = set()
            for counter in row.field_counters.values():
                doc_terms.update(counter.keys())
            self._doc_freq.update(doc_terms)
        self._avg_doc_len = total_len / len(self._indexed) if self._indexed else 1.0

    def _build_query_text(
        self,
        query: TroubleshootingQuery,
        *,
        mode: TroubleshootingRetrievalMode,
    ) -> tuple[str, ScrubbedLogResult, int, int]:
        raw_parts = [query.title, query.raw_log]
        raw_text = "\n".join(part for part in raw_parts if part.strip())
        scrubbed = scrub_log_text(query.raw_log)
        raw_tokens = estimate_tokens(raw_text)

        if mode == "raw_bm25":
            effective_text = raw_text
        else:
            compact_parts = [
                query.title.strip(),
                scrubbed.canonical_signature if scrubbed.canonical_signature != "<EMPTY_LOG>" else "",
                " ".join(query.changed_files),
            ]
            effective_text = "\n".join(part for part in compact_parts if part)
        effective_tokens = estimate_tokens(effective_text)
        return effective_text, scrubbed, raw_tokens, effective_tokens

    def _bm25_rank(self, query_text: str) -> list[tuple[_IndexedDoc, float]]:
        terms = list(dict.fromkeys(tokenize_troubleshooting_text(query_text)))
        if not terms or not self._indexed:
            return []
        doc_count = len(self._indexed)
        scored: list[tuple[_IndexedDoc, float]] = []
        for row in self._indexed:
            length_norm = BM25_K1 * (1.0 - BM25_B + BM25_B * row.document_length / max(self._avg_doc_len, 1.0))
            score = 0.0
            for term in terms:
                weighted_tf = sum(
                    float(row.field_counters[field].get(term, 0)) * weight
                    for field, weight in self.FIELD_WEIGHTS.items()
                )
                if weighted_tf <= 0.0:
                    continue
                df = float(self._doc_freq.get(term, 0))
                idf = math.log1p((doc_count - df + 0.5) / (df + 0.5))
                score += idf * (weighted_tf * (BM25_K1 + 1.0)) / (weighted_tf + length_norm)
            if score > 0.0:
                scored.append((row, score))
        scored.sort(key=lambda item: (item[1], item[0].doc.doc_id), reverse=True)
        return scored

    def _vector_rank(self, query_text: str) -> list[tuple[_IndexedDoc, float]]:
        if not query_text.strip() or not self._indexed:
            return []
        query_vec = self._embed_fn(query_text)
        scored: list[tuple[_IndexedDoc, float]] = []
        for row in self._indexed:
            sim = _cosine_similarity(query_vec, row.embedding)
            if sim > 0.0:
                scored.append((row, sim))
        scored.sort(key=lambda item: (item[1], item[0].doc.doc_id), reverse=True)
        return scored

    def _fingerprint_matches(self, scrubbed: ScrubbedLogResult) -> list[_IndexedDoc]:
        if not scrubbed.fingerprint:
            return []
        line_fps = {
            hashlib.sha256(line.encode("utf-8")).hexdigest()
            for line in scrubbed.canonical_signature.splitlines()
            if line and line != "<EMPTY_LOG>"
        }
        exact_matches: list[_IndexedDoc] = []
        line_matches: list[_IndexedDoc] = []
        for row in self._indexed:
            if not row.fingerprint:
                continue
            if row.fingerprint == scrubbed.fingerprint:
                exact_matches.append(row)
            elif row.fingerprint in line_fps:
                line_matches.append(row)
        return [*exact_matches, *line_matches]

    def search(
        self,
        query: TroubleshootingQuery,
        *,
        mode: TroubleshootingRetrievalMode = "hybrid_rerank",
        stale_policy: StalePolicy = "filter",
        rrf_k: float = RRF_K,
        rrf_weight_fingerprint: float = RRF_WEIGHT_FINGERPRINT,
        rrf_weight_bm25: float = RRF_WEIGHT_BM25,
        rrf_weight_vector: float = RRF_WEIGHT_VECTOR,
        stale_score_multiplier: float = STALE_SCORE_MULTIPLIER,
        fingerprint_match_bonus: float = FINGERPRINT_MATCH_BONUS,
    ) -> TroubleshootingSearchResult:
        query_text, scrubbed, raw_tokens, effective_tokens = self._build_query_text(query, mode=mode)
        compression_ratio = round(effective_tokens / raw_tokens, 4) if raw_tokens > 0 else 1.0
        reduction_rate = round(max(0.0, 1.0 - compression_ratio), 4) if raw_tokens > 0 else 0.0

        bm25_ranked = self._bm25_rank(query_text)
        max_bm25 = bm25_ranked[0][1] if bm25_ranked else 1.0

        if mode in {"raw_bm25", "scrubbed_bm25"}:
            selected = bm25_ranked[: query.top_k]
            hits = [
                TroubleshootingHit(
                    doc_id=row.doc.doc_id,
                    title=row.doc.title,
                    source_type=row.doc.source_type,
                    score=round(score / max_bm25, 4),
                    rank=rank,
                    stale=row.stale,
                    fingerprint_match=False,
                    channels=["bm25"],
                    snippet=row.doc.content[:260],
                    metadata=row.meta,
                    rank_reason=f"bm25 ({mode})",
                )
                for rank, (row, score) in enumerate(selected, start=1)
            ]
            return TroubleshootingSearchResult(
                query_id=query.query_id,
                mode=mode,
                query_fingerprint=scrubbed.fingerprint,
                raw_tokens=raw_tokens,
                effective_query_tokens=effective_tokens,
                token_reduction_rate=reduction_rate,
                token_compression_ratio=compression_ratio,
                excluded_non_rag_sources=self.excluded_non_rag_sources,
                hits=hits,
                trace={"bm25_candidates": len(bm25_ranked), "vector_candidates": 0, "fingerprint_hits": 0},
            )

        vector_ranked = self._vector_rank(query_text)
        max_vec = vector_ranked[0][1] if vector_ranked else 1.0
        fp_matches = self._fingerprint_matches(scrubbed)

        fused: dict[str, dict[str, Any]] = {}

        def _ensure_entry(row: _IndexedDoc) -> dict[str, Any]:
            existing = fused.get(row.doc.doc_id)
            if existing is None:
                existing = {
                    "row": row,
                    "rrf_score": 0.0,
                    "keyword_score": 0.0,
                    "vector_score": 0.0,
                    "fingerprint_match": False,
                    "sources": [],
                }
                fused[row.doc.doc_id] = existing
            return existing

        for rank, row in enumerate(fp_matches, start=1):
            entry = _ensure_entry(row)
            entry["rrf_score"] += rrf_weight_fingerprint / (rrf_k + rank)
            entry["fingerprint_match"] = True
            entry["sources"].append("fingerprint")

        for rank, (row, score) in enumerate(bm25_ranked[: max(query.top_k * 8, 40)], start=1):
            entry = _ensure_entry(row)
            entry["rrf_score"] += rrf_weight_bm25 / (rrf_k + rank)
            entry["keyword_score"] = round(score / max_bm25, 4)
            entry["sources"].append("keyword")

        for rank, (row, score) in enumerate(vector_ranked[: max(query.top_k * 8, 40)], start=1):
            entry = _ensure_entry(row)
            entry["rrf_score"] += rrf_weight_vector / (rrf_k + rank)
            entry["vector_score"] = round(score / max_vec, 4)
            entry["sources"].append("vector")

        ordered = sorted(
            fused.values(),
            key=lambda item: (item["rrf_score"], item["fingerprint_match"], item["row"].doc.doc_id),
            reverse=True,
        )
        max_rrf = ordered[0]["rrf_score"] if ordered else 1.0

        candidates: list[dict[str, Any]] = []
        for item in ordered:
            row: _IndexedDoc = item["row"]
            norm_rrf = round(item["rrf_score"] / max_rrf, 4) if max_rrf > 0 else 0.0
            candidates.append(
                {
                    "id": row.doc.doc_id,
                    "title": row.doc.title,
                    "source_type": row.doc.source_type,
                    "snippet": row.doc.content[:320],
                    "score": norm_rrf,
                    "combined_score": norm_rrf,
                    "keyword_score": item["keyword_score"],
                    "vector_score": item["vector_score"],
                    "fingerprint_match": item["fingerprint_match"],
                    "metadata": row.meta,
                    "retrieval": {
                        "sources": list(dict.fromkeys(item["sources"])),
                        "fusion_method": "rrf",
                        "rrf_score": round(item["rrf_score"], 6),
                    },
                }
            )

        if mode == "hybrid_rrf":
            final_items = candidates[: query.top_k]
            stale_filtered = 0
        else:
            before_count = len(candidates)
            final_items = rerank_documents(
                query_text,
                candidates,
                limit=query.top_k,
                stale_policy=stale_policy,
                stale_score_multiplier=stale_score_multiplier,
                fingerprint_match_bonus=fingerprint_match_bonus,
            )
            stale_filtered = max(
                0,
                sum(1 for item in candidates if is_stale_document(item.get("metadata")))
                - sum(1 for item in final_items if is_stale_document(item.get("metadata"))),
            )
            if stale_policy == "downweight":
                stale_filtered = 0
            else:
                stale_filtered = min(stale_filtered, before_count)

        hits = [
            TroubleshootingHit(
                doc_id=str(item["id"]),
                title=str(item["title"]),
                source_type=str(item["source_type"]),
                score=float(item.get("rerank_score") if mode == "hybrid_rerank" else item.get("score") or 0.0),
                rank=rank,
                stale=is_stale_document(item.get("metadata")),
                fingerprint_match=bool(item.get("fingerprint_match")),
                channels=list((item.get("retrieval") or {}).get("sources") or []),
                snippet=str(item.get("snippet") or "")[:260],
                metadata=dict(item.get("metadata") or {}),
                rank_reason=str(item.get("rank_reason") or "rrf"),
            )
            for rank, item in enumerate(final_items, start=1)
        ]
        return TroubleshootingSearchResult(
            query_id=query.query_id,
            mode=mode,
            query_fingerprint=scrubbed.fingerprint,
            raw_tokens=raw_tokens,
            effective_query_tokens=effective_tokens,
            token_reduction_rate=reduction_rate,
            token_compression_ratio=compression_ratio,
            excluded_non_rag_sources=self.excluded_non_rag_sources,
            hits=hits,
            trace={
                "bm25_candidates": len(bm25_ranked),
                "vector_candidates": len(vector_ranked),
                "fingerprint_hits": len(fp_matches),
                "stale_policy": stale_policy if mode == "hybrid_rerank" else "none",
                "stale_filtered": stale_filtered,
            },
        )


def search_troubleshooting_db(
    db: Session,
    repo_id: str | uuid.UUID,
    raw_log: str,
    *,
    title: str = "",
    changed_files: list[str] | None = None,
    mode: TroubleshootingRetrievalMode = "hybrid_rerank",
    top_k: int = 5,
    stale_policy: StalePolicy = "filter",
    rrf_k: float = RRF_K,
    rrf_weight_fingerprint: float = RRF_WEIGHT_FINGERPRINT,
    rrf_weight_bm25: float = RRF_WEIGHT_BM25,
    rrf_weight_vector: float = RRF_WEIGHT_VECTOR,
    stale_score_multiplier: float = STALE_SCORE_MULTIPLIER,
    fingerprint_match_bonus: float = FINGERPRINT_MATCH_BONUS,
    exclude_source_id: str | uuid.UUID | None = None,
    max_chunks_per_source: int = 1,
    embed_fn: Callable[[str], list[float]] | None = None,
) -> TroubleshootingSearchResult:
    repo_uuid = repo_id if isinstance(repo_id, uuid.UUID) else uuid.UUID(str(repo_id))
    exclude_uuid: uuid.UUID | None = None
    if exclude_source_id is not None and str(exclude_source_id).strip():
        try:
            exclude_uuid = (
                exclude_source_id
                if isinstance(exclude_source_id, uuid.UUID)
                else uuid.UUID(str(exclude_source_id))
            )
        except ValueError:
            exclude_uuid = None

    row_query = db.query(Document).filter(
        Document.repo_id == repo_uuid,
        Document.source_type.in_(sorted(RAG_SOURCE_TYPES)),
    )
    if exclude_uuid is not None:
        row_query = row_query.filter(Document.source_id != exclude_uuid)
    rows = row_query.all()
    docs: list[TroubleshootingDocument] = []
    for row in rows:
        meta = dict(row.meta or {})
        meta.setdefault("source_id", str(row.source_id))
        clean_title = (row.title or "").strip() or str(row.id)
        clean_content = (row.content or "").strip() or clean_title
        docs.append(
            TroubleshootingDocument(
                doc_id=str(row.id),
                title=clean_title,
                content=clean_content,
                source_type=row.source_type,
                path=str(meta.get("path")) if meta.get("path") else None,
                labels=[str(x) for x in meta.get("labels") or []],
                error_fingerprint=str(meta.get("error_fingerprint")) if meta.get("error_fingerprint") else None,
                error_signature=str(meta.get("error_signature")) if meta.get("error_signature") else None,
                stale=is_stale_document(meta),
                superseded_by=str(meta.get("superseded_by")) if meta.get("superseded_by") else None,
                updated_at=str(meta.get("updated_at")) if meta.get("updated_at") else None,
                metadata=meta,
            )
        )
    retriever = TroubleshootingRetriever(docs, embed_fn=embed_fn)
    fetch_k = min(50, max(top_k * 6, 30)) if max_chunks_per_source > 0 else top_k
    query = TroubleshootingQuery(
        query_id=f"db-{repo_uuid.hex[:8]}",
        raw_log=raw_log,
        title=title,
        changed_files=list(changed_files or []),
        top_k=fetch_k,
    )
    result = retriever.search(
        query,
        mode=mode,
        stale_policy=stale_policy,
        rrf_k=rrf_k,
        rrf_weight_fingerprint=rrf_weight_fingerprint,
        rrf_weight_bm25=rrf_weight_bm25,
        rrf_weight_vector=rrf_weight_vector,
        stale_score_multiplier=stale_score_multiplier,
        fingerprint_match_bonus=fingerprint_match_bonus,
    )
    if max_chunks_per_source > 0 and result.hits:
        source_counts: Counter[tuple[str, str]] = Counter()
        deduped_hits: list[TroubleshootingHit] = []
        for hit in result.hits:
            source_id = str(hit.metadata.get("source_id") or hit.doc_id)
            key = (hit.source_type, source_id)
            if source_counts[key] >= max_chunks_per_source:
                continue
            source_counts[key] += 1
            deduped_hits.append(hit.model_copy(update={"rank": len(deduped_hits) + 1}))
            if len(deduped_hits) >= top_k:
                break
        result = result.model_copy(update={"hits": deduped_hits})
    return result
