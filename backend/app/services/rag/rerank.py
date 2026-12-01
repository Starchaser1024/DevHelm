import math
import re
from datetime import datetime, timezone
from typing import Any, Literal

from app.core.config import settings

StalePolicy = Literal["keep", "downweight", "filter"]
STALE_SCORE_MULTIPLIER = 0.35
FINGERPRINT_MATCH_BONUS = 0.24


def is_stale_document(metadata: dict[str, Any] | None) -> bool:
    meta = metadata or {}
    return bool(
        meta.get("stale") is True
        or meta.get("outdated") is True
        or meta.get("deprecated") is True
        or str(meta.get("freshness") or "").strip().lower() == "stale"
        or bool(meta.get("superseded_by"))
    )


def _tokens(text: str) -> list[str]:
    lowered = text.lower()
    tokens = re.findall(r"[a-z0-9_\-]+", lowered)
    for segment in re.findall(r"[\u4e00-\u9fff]+", lowered):
        tokens.extend(segment)
        tokens.extend(segment[index : index + 2] for index in range(max(0, len(segment) - 1)))
    return tokens


def _normalise(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        return 0.0
    return max(0.0, min(1.0, value))


def _candidate_text(candidate: dict[str, Any]) -> str:
    metadata = candidate.get("metadata") or {}
    path = str(metadata.get("path") or "")
    return "\n".join(
        [
            str(candidate.get("title") or ""),
            path,
            str(candidate.get("snippet") or ""),
        ]
    ).lower()


def _freshness_bonus(metadata: dict[str, Any]) -> float:
    for key in ("updated_at", "created_at", "merged_at", "closed_at"):
        value = metadata.get(key)
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        age_days = max(0, (datetime.now(timezone.utc) - parsed).days)
        if age_days <= 30:
            return 0.04
        if age_days <= 180:
            return 0.02
        return 0.0
    return 0.0


def _heuristic_score(
    query: str,
    candidate: dict[str, Any],
    *,
    stale_policy: StalePolicy = "downweight",
    stale_score_multiplier: float = STALE_SCORE_MULTIPLIER,
    fingerprint_match_bonus: float = FINGERPRINT_MATCH_BONUS,
) -> tuple[float, str, bool]:
    terms = _tokens(query)
    metadata = candidate.get("metadata") or {}
    stale = is_stale_document(metadata)
    if not terms:
        base_only = _normalise(float(candidate.get("score") or 0.0))
        if stale and stale_policy == "downweight":
            return _normalise(base_only * stale_score_multiplier), "base score only, stale doc downweighted", True
        return base_only, "base score only", False
    text = _candidate_text(candidate)
    title = str(candidate.get("title") or "").lower()
    path = str(metadata.get("path") or "").lower()
    matched = [term for term in terms if term in text]
    coverage = len(set(matched)) / max(len(set(terms)), 1)
    title_hits = sum(1 for term in terms if term in title)
    path_hits = sum(1 for term in terms if term in path)
    phrase_bonus = 0.12 if query.lower().strip() and query.lower().strip() in text else 0.0
    source_bonus = 0.08 if len({term for term in terms if term in text}) >= 2 else 0.0
    base = _normalise(float(candidate.get("score") or 0.0))
    keyword = _normalise(float(candidate.get("keyword_score") or 0.0))
    vector = _normalise(float(candidate.get("vector_score") or 0.0))
    sources = set((candidate.get("retrieval") or {}).get("sources") or [])
    dual_recall_bonus = 0.05 if {"vector", "keyword"}.issubset(sources) else 0.0
    fingerprint_match = bool(candidate.get("fingerprint_match") or "fingerprint" in sources)
    fingerprint_bonus = fingerprint_match_bonus if fingerprint_match else 0.0
    freshness_bonus = 0.0 if stale else _freshness_bonus(metadata)
    source_type = str(candidate.get("source_type") or "").lower()
    source_type_bonus = 0.03 if source_type and any(term in source_type for term in terms) else 0.0
    score = (
        0.31 * base
        + 0.20 * vector
        + 0.16 * keyword
        + 0.17 * coverage
        + 0.04 * min(title_hits, 3) / 3
        + 0.02 * min(path_hits, 3) / 3
        + phrase_bonus
        + source_bonus
        + dual_recall_bonus
        + fingerprint_bonus
        + freshness_bonus
        + source_type_bonus
    )
    stale_penalized = False
    if stale and stale_policy == "downweight":
        score *= stale_score_multiplier
        stale_penalized = True
    reasons = []
    if fingerprint_match:
        reasons.append("exact fingerprint match")
    if coverage:
        reasons.append(f"matched {len(set(matched))}/{len(set(terms))} query terms")
    if title_hits:
        reasons.append("title match")
    if path_hits:
        reasons.append("path match")
    if vector:
        reasons.append("vector candidate")
    if keyword:
        reasons.append("keyword candidate")
    if dual_recall_bonus:
        reasons.append("dual recall")
    if freshness_bonus:
        reasons.append("fresh evidence")
    if source_type_bonus:
        reasons.append("source type match")
    if stale_penalized:
        reasons.append("stale doc downweighted")
    return _normalise(score), ", ".join(reasons) or "弱关键词匹配", stale_penalized


def rerank_documents(
    query: str,
    candidates: list[dict[str, Any]],
    limit: int,
    *,
    stale_policy: StalePolicy = "downweight",
    stale_score_multiplier: float = STALE_SCORE_MULTIPLIER,
    fingerprint_match_bonus: float = FINGERPRINT_MATCH_BONUS,
) -> list[dict[str, Any]]:
    if not candidates:
        return []
    working = candidates
    if stale_policy == "filter":
        working = [item for item in candidates if not is_stale_document(item.get("metadata"))]
        if not working:
            return []
    top_n = min(max(settings.rag_rerank_top_n, limit), len(working))
    head = working[:top_n]
    tail = working[top_n:]
    ranked: list[dict[str, Any]] = []
    for candidate in head:
        heuristic_score, heuristic_reason, stale_penalized = _heuristic_score(
            query,
            candidate,
            stale_policy=stale_policy,
            stale_score_multiplier=stale_score_multiplier,
            fingerprint_match_bonus=fingerprint_match_bonus,
        )
        ranked.append(
            {
                **candidate,
                "score": round(heuristic_score, 4),
                "rerank_score": round(heuristic_score, 4),
                "rank_reason": heuristic_reason,
                "stale_penalized": stale_penalized,
                "retrieval": {
                    **(candidate.get("retrieval") or {}),
                    "rerank_mode": "heuristic",
                    "rerank_score": round(heuristic_score, 4),
                    "rank_reason": heuristic_reason,
                    "stale_policy": stale_policy,
                    "stale_penalized": stale_penalized,
                },
            }
        )
    ranked.sort(
        key=lambda item: (
            float(item.get("rerank_score") or item.get("score") or 0.0),
            float(item.get("combined_score") or 0.0),
        ),
        reverse=True,
    )
    return [*ranked, *tail][:limit]
