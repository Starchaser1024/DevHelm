from __future__ import annotations

from typing import Any, Literal

from app.schemas.verifier import (
    EvidenceAnchor,
    VerificationReceipt,
    VerificationStatus,
    VerificationTransition,
)
from app.services.pr_acceptance import evaluate_acceptance_report
from app.services.verifiers.base import canonical_sha256


class HTTPBehavioralVerifier:
    """Adapts change-verifier report_version=1 payloads into unified VerificationReceipts."""

    verifier_kind: Literal["http_behavioral"] = "http_behavioral"
    verifier_name: str = "change_verifier_v1_adapter"

    def verify(self, spec: dict[str, Any]) -> VerificationReceipt:
        evaluated = evaluate_acceptance_report(spec)
        summary_model = evaluated["summary"]
        report_sha256: str = evaluated["report_sha256"]
        rule_status = str(summary_model.rule_status or "draft").lower()
        checks = evaluated["report"].get("checks") or []
        pre_existing_ids: list[str] = []
        fixed_ids: list[str] = []
        for check in checks:
            if not isinstance(check, dict):
                continue
            raw_cls = check.get("classification")
            code = (
                str(raw_cls.get("code") or "").strip().lower()
                if isinstance(raw_cls, dict)
                else str(raw_cls or "").strip().lower()
            )
            check_id = str(check.get("id") or check.get("name") or "").strip()
            if code == "pre_existing" and check_id:
                pre_existing_ids.append(check_id)
            elif code == "fixed" and check_id:
                fixed_ids.append(check_id)

        anchors: list[EvidenceAnchor] = []
        seen_locators: set[str] = set()
        citation_dicts: list[dict[str, Any]] = [
            *(c for item in evaluated["blocking_findings"] for c in item.get("citations") or []),
            *(c for item in evaluated["evidence_gaps"] for c in item.get("citations") or []),
            *evaluated["positive_proofs"],
        ]
        for citation in citation_dicts:
            locator = str(citation.get("locator") or "").strip()
            if not locator or locator in seen_locators:
                continue
            seen_locators.add(locator)
            anchors.append(
                EvidenceAnchor(
                    source_type="acceptance_report",
                    locator=locator,
                    title=str(citation.get("title") or locator),
                    snippet=str(citation.get("snippet") or locator)[:260],
                    sha256=report_sha256,
                    version_ref=str(citation.get("version_ref") or f"sha256:{report_sha256[:12]}"),
                    stale=bool(citation.get("stale", False)),
                )
            )

        if not anchors:
            anchors.append(
                EvidenceAnchor(
                    source_type="acceptance_report",
                    locator=f"acceptance:run:{summary_model.run_id}",
                    title=summary_model.task_name or "HTTP behavioral acceptance report",
                    snippet=summary_model.headline or "change-verifier report_version=1",
                    sha256=report_sha256,
                    version_ref=f"rule:v{summary_model.rule_version}@run:{summary_model.run_id}",
                )
            )

        blocking_findings = list(evaluated["blocking_findings"])
        evidence_gaps = list(evaluated["evidence_gaps"])

        if pre_existing_ids:
            pre_anchors: list[EvidenceAnchor] = []
            for check_id in pre_existing_ids:
                locator = f"check:{check_id}"
                pre_anchor = EvidenceAnchor(
                    source_type="acceptance_report",
                    locator=locator,
                    title=f"基线既有失败检查项：{check_id}",
                    snippet=f"检查项 `{check_id}` 在修改前与修改后均失败（pre_existing），非本次变更引入。",
                    sha256=report_sha256,
                    version_ref=f"rule:v{summary_model.rule_version}@run:{summary_model.run_id}",
                )
                pre_anchors.append(pre_anchor)
                if locator not in seen_locators:
                    seen_locators.add(locator)
                    anchors.append(pre_anchor)
                evidence_gaps.append(
                    {
                        "gap_id": f"gap-preexisting-{check_id}",
                        "category": "pre_existing_failure",
                        "title": f"基线已存在行为验收失败：{check_id}",
                        "description": f"检查项 `{check_id}` 在 baseline 与 candidate 均失败（pre_existing），不作为本 PR P1 阻塞。",
                        "required_evidence": "确认该基线问题已单独建单跟踪，无需阻断当前 PR。",
                        "locator": locator,
                        "citations": [pre_anchor.to_pr_citation_dict()],
                    }
                )

        if rule_status != "confirmed":
            status: VerificationStatus = "unverifiable"
            transition: VerificationTransition = "unverifiable"
            deterministic = False
            should_block_p1 = False
            blocking_findings = []
        elif evaluated["blocking_check_ids"]:
            status = "failed"
            transition = "regression"
            deterministic = True
            should_block_p1 = True
        elif evaluated["evidence_gap_ids"]:
            status = "unverifiable"
            transition = "unverifiable"
            deterministic = False
            should_block_p1 = False
        elif pre_existing_ids and not evaluated["positive_check_ids"]:
            status = "failed"
            transition = "pre_existing"
            deterministic = True
            should_block_p1 = False
        elif fixed_ids:
            status = "passed"
            transition = "red_to_green"
            deterministic = True
            should_block_p1 = False
        else:
            status = "passed"
            transition = "green"
            deterministic = True
            should_block_p1 = False

        receipt_sha = canonical_sha256(
            {
                "verifier": self.verifier_name,
                "report_sha256": report_sha256,
                "status": status,
                "transition": transition,
            }
        )
        return VerificationReceipt(
            verifier_kind=self.verifier_kind,
            verifier_name=self.verifier_name,
            check_name=summary_model.task_name or f"change-verifier-task-{summary_model.task_id}",
            status=status,
            transition=transition,
            deterministic=deterministic,
            should_block_p1=should_block_p1,
            receipt_sha256=receipt_sha,
            summary=summary_model.headline,
            evidence_anchors=anchors,
            blocking_findings=blocking_findings,
            evidence_gaps=evidence_gaps,
            metadata={
                "report_version": 1,
                "report_sha256": report_sha256,
                "rule_status": rule_status,
                "blocking_check_ids": evaluated["blocking_check_ids"],
                "evidence_gap_ids": evaluated["evidence_gap_ids"],
                "positive_check_ids": evaluated["positive_check_ids"],
                "pre_existing_check_ids": pre_existing_ids,
                "has_confirmed_expected_change": evaluated["has_confirmed_expected_change"],
                "has_confirmed_positive_proof": evaluated["has_confirmed_positive_proof"],
            },
        )
