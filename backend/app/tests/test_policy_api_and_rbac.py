from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.models import AuditLog, Base, PRFile, PullRequest, Repository
from app.db.session import get_db
from app.main import create_app
from app.schemas.policy_evolution import PolicyConfig, ReviewGatePolicyConfig, ToolRoutingBudgetPolicyConfig
from app.services.agents.chat_agent import ChatAgent
from app.services.agents.workflow_orchestrator import WorkflowOrchestrator
from app.services.chat_runtime.conversation_tools import _build_conversation_tools
from app.services.chat_runtime.workflow_runtime import _build_engineering_workflow_runtime
from app.services.chat_runtime.workspace_tools import _client_context
from app.services.llm.client import LLMClient
from app.services.rag.vector_store import reset_milvus_store_cache


class _NoopLLM:
    model = "deterministic-test"

    async def chat_json(self, _system_prompt, _user_payload):
        return {}


@pytest.fixture()
def policy_env(monkeypatch):
    monkeypatch.setattr(settings, "milvus_enabled", False)
    monkeypatch.setattr(settings, "auto_sync_enabled", False)
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "api_auth_token", None)
    monkeypatch.setattr(settings, "auth_demo_fallback_enabled", True)
    monkeypatch.setattr(LLMClient, "chat_json", _NoopLLM().chat_json)
    reset_milvus_store_cache()

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionTesting = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    app = create_app()

    def _override_get_db():
        session = SessionTesting()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    db = SessionTesting()
    try:
        with TestClient(app) as test_client:
            yield test_client, db
    finally:
        db.close()
        engine.dispose()


def _create_repo(db, full_name: str) -> Repository:
    owner, name = full_name.split("/", 1)
    repo = Repository(owner=owner, name=name, full_name=full_name, provider="github")
    db.add(repo)
    db.commit()
    db.refresh(repo)
    return repo


def test_policy_lifecycle_canary_rollback_and_rbac(policy_env) -> None:
    client, db = policy_env
    repo = _create_repo(db, "example/policy-lifecycle")
    owner_headers = {"X-DevHelm-Role": "owner", "X-DevHelm-User": "owner-1"}
    viewer_headers = {"X-DevHelm-Role": "viewer", "X-DevHelm-User": "viewer-1"}
    dev_headers = {"X-DevHelm-Role": "developer", "X-DevHelm-User": "dev-1"}

    # Read endpoints work for viewer without mutating DB
    res_active = client.get("/api/policies/active", params={"repo_id": str(repo.id)}, headers=viewer_headers)
    assert res_active.status_code == 200
    assert res_active.json()["resolved_source"] == "default"
    assert res_active.json()["active_policy"] is None

    # Mutation endpoints require settings:manage (viewer & developer rejected with 403)
    v1_payload = {
        "repo_id": str(repo.id),
        "policy": PolicyConfig().canonical_dict(),
        "source": "manual",
        "notes": "Baseline policy v1",
    }
    assert client.post("/api/policies", json=v1_payload, headers=viewer_headers).status_code == 403
    assert client.post("/api/policies", json=v1_payload, headers=dev_headers).status_code == 403

    # Owner creates and activates v1
    r_v1 = client.post("/api/policies", json=v1_payload, headers=owner_headers)
    assert r_v1.status_code == 201
    v1_id = r_v1.json()["id"]
    assert r_v1.json()["version_number"] == 1
    assert r_v1.json()["status"] == "candidate"

    r_act1 = client.post(f"/api/policies/{v1_id}/activate", json={"note": "activate v1"}, headers=owner_headers)
    assert r_act1.status_code == 200
    assert r_act1.json()["status"] == "active"
    assert r_act1.json()["traffic_percentage"] == 100

    # Owner creates v2 with truncated-hunk suppression enabled and stages 50% canary
    v2_cfg = PolicyConfig(review_gate=ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=True))
    r_v2 = client.post(
        "/api/policies",
        json={"repo_id": str(repo.id), "policy": v2_cfg.canonical_dict(), "notes": "v2 canary"},
        headers=owner_headers,
    )
    assert r_v2.status_code == 201
    v2_id = r_v2.json()["id"]
    assert r_v2.json()["version_number"] == 2
    assert r_v2.json()["parent_version_id"] == v1_id
    assert "review_gate.suppress_truncated_hunk_removal_fp" in r_v2.json()["diff_from_parent_json"]

    assert (
        client.post(f"/api/policies/{v2_id}/canary", json={"traffic_percentage": 50}, headers=dev_headers).status_code
        == 403
    )
    r_canary = client.post(
        f"/api/policies/{v2_id}/canary",
        json={"traffic_percentage": 50, "note": "50% canary"},
        headers=owner_headers,
    )
    assert r_canary.status_code == 200
    assert r_canary.json()["status"] == "canary"
    assert r_canary.json()["traffic_percentage"] == 50

    # Deterministic hash-bucket canary routing resolves both active and canary across keys
    seen_sources: set[str] = set()
    first_choice = client.get(
        "/api/policies/active",
        params={"repo_id": str(repo.id), "routing_key": "pr:stable-key"},
        headers=viewer_headers,
    ).json()["resolved_source"]
    second_choice = client.get(
        "/api/policies/active",
        params={"repo_id": str(repo.id), "routing_key": "pr:stable-key"},
        headers=viewer_headers,
    ).json()["resolved_source"]
    assert first_choice == second_choice

    for idx in range(40):
        choice = client.get(
            "/api/policies/active",
            params={"repo_id": str(repo.id), "routing_key": f"pr:{idx}"},
            headers=viewer_headers,
        ).json()["resolved_source"]
        seen_sources.add(choice)
    assert seen_sources == {"active", "canary"}

    # Activate v2 -> v1 becomes archived
    r_act2 = client.post(f"/api/policies/{v2_id}/activate", json={}, headers=owner_headers)
    assert r_act2.status_code == 200
    assert r_act2.json()["status"] == "active"
    assert client.get(f"/api/policies/{v1_id}", headers=viewer_headers).json()["status"] == "archived"

    # One-click rollback restores v1 and marks v2 rolled_back
    assert (
        client.post("/api/policies/rollback", json={"repo_id": str(repo.id), "reason": "nope"}, headers=dev_headers).status_code
        == 403
    )
    r_rb = client.post(
        "/api/policies/rollback",
        json={"repo_id": str(repo.id), "reason": "revert false-negative"},
        headers=owner_headers,
    )
    assert r_rb.status_code == 200
    assert r_rb.json()["id"] == v1_id
    assert r_rb.json()["status"] == "active"
    assert client.get(f"/api/policies/{v2_id}", headers=viewer_headers).json()["status"] == "rolled_back"

    # Rolled-back policy cannot be re-activated directly (409 Conflict)
    assert client.post(f"/api/policies/{v2_id}/activate", json={}, headers=owner_headers).status_code == 409

    # Cross-scope rollback is rejected (409 Conflict)
    other_repo = _create_repo(db, "example/other-scope")
    r_other = client.post(
        "/api/policies",
        json={"repo_id": str(other_repo.id), "policy": PolicyConfig().canonical_dict()},
        headers=owner_headers,
    )
    other_policy_id = r_other.json()["id"]
    assert (
        client.post(
            "/api/policies/rollback",
            json={"repo_id": str(repo.id), "target_version_id": other_policy_id, "reason": "cross"},
            headers=owner_headers,
        ).status_code
        == 409
    )


def test_db_evolution_run_promotes_general_truncated_hunk_rule_and_cleans_up_on_repo_delete(
    policy_env,
) -> None:
    client, db = policy_env
    repo = _create_repo(db, "example/rsi-e2e")
    owner_headers = {"X-DevHelm-Role": "owner", "X-DevHelm-User": "owner-e2e"}

    # Seed two independent PRs with truncated mid-deletion hunks + human false_positive feedback
    # so strict dev/held_out half-split has 1 dev feedback and 1 unseen held-out feedback.
    for pr_num in (11, 12):
        pr = PullRequest(
            repo_id=repo.id,
            number=pr_num,
            title=f"Refactor SQL loader #{pr_num}",
            body="Per-row decode guard.",
            state="open",
            author="contrib",
        )
        db.add(pr)
        db.flush()
        db.add(
            PRFile(
                pr_id=pr.id,
                filename=f"backend/app/persistence/store_{pr_num}.py",
                status="modified",
                additions=18,
                deletions=4,
                patch=(
                    "@@ -50,40 +51,60 @@\n"
                    "+def _safe_decode(raw):\n"
                    "+    return raw or {}\n"
                    " def _load(session, user_id, key):\n"
                    "-    stmt = select(Item).where(Item.user_id == user_id, Item.key == key.lower("
                ),
            )
        )
        db.add(
            PRFile(
                pr_id=pr.id,
                filename=f"backend/tests/test_store_{pr_num}.py",
                status="added",
                additions=10,
                deletions=0,
                patch="@@ -1,0 +1,10 @@\n+def test_safe_decode():\n+    assert True\n",
            )
        )
        db.commit()
        db.refresh(pr)

        fb_res = client.post(
            f"/api/pull-requests/{pr.id}/feedback",
            json={
                "label": "false_positive",
                "note": "Truncated diff hunk falsely triggered auth guard removal.",
            },
            headers=owner_headers,
        )
        assert fb_res.status_code == 200

    # Trigger DB evolution run with auto_canary_percentage=25
    evo_res = client.post(
        "/api/policies/evolution-runs",
        json={"repo_id": str(repo.id), "include_feedback": True, "auto_canary_percentage": 25},
        headers=owner_headers,
    )
    assert evo_res.status_code == 201
    evo_data = evo_res.json()
    assert evo_data["status"] == "promoted"
    assert evo_data["dev_case_count"] == 1
    assert evo_data["held_out_case_count"] == 11  # 10 builtin + 1 held-out feedback
    cand_id = evo_data["candidate_policy_id"]
    assert cand_id is not None

    cand_row = client.get(f"/api/policies/{cand_id}", headers=owner_headers).json()
    assert cand_row["status"] == "canary"
    assert cand_row["traffic_percentage"] == 25
    assert cand_row["policy_json"]["review_gate"]["suppress_truncated_hunk_removal_fp"] is True

    # Activate candidate and verify live PR analysis endpoint honors the evolved policy
    act = client.post(f"/api/policies/{cand_id}/activate", json={}, headers=owner_headers)
    assert act.status_code == 200

    target_pr = db.query(PullRequest).filter(PullRequest.repo_id == repo.id, PullRequest.number == 12).one()
    pr_res = client.post(
        f"/api/pull-requests/{target_pr.id}/analyze",
        params={"use_pr_snapshot": "false"},
        headers=owner_headers,
    )
    assert pr_res.status_code == 200
    assert pr_res.json()["result"]["blocking_findings"] == []

    # Verify list & get evolution-runs endpoints
    runs = client.get("/api/policies/evolution-runs", params={"repo_id": str(repo.id)}, headers=owner_headers)
    assert runs.status_code == 200
    assert len(runs.json()) == 1
    detail = client.get(f"/api/policies/evolution-runs/{evo_data['id']}", headers=owner_headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == evo_data["id"]

    # Deleting the repo cleans up repo-scoped EvolutionRun and PolicyVersion rows without FK errors
    del_res = client.delete(f"/api/repos/{repo.id}", headers=owner_headers)
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True

    # Non-existent policy/run IDs return 404
    missing_id = str(uuid.uuid4())
    assert client.get(f"/api/policies/{missing_id}", headers=owner_headers).status_code == 404
    assert client.get(f"/api/policies/evolution-runs/{missing_id}", headers=owner_headers).status_code == 404


def test_rejected_policy_from_evolution_run_cannot_be_canaried_or_activated(policy_env) -> None:
    client, db = policy_env
    repo = _create_repo(db, "example/rsi-reject")
    owner_headers = {"X-DevHelm-Role": "owner", "X-DevHelm-User": "owner-rej"}

    # Seed only 1 feedback PR -> dev gets 1, held-out has only builtin 10 cases -> zero held-out gain -> REJECTED
    pr = PullRequest(
        repo_id=repo.id,
        number=21,
        title="Single truncated PR",
        body="Only one feedback record.",
        state="open",
        author="contrib",
    )
    db.add(pr)
    db.flush()
    db.add(
        PRFile(
            pr_id=pr.id,
            filename="backend/app/persistence/single.py",
            status="modified",
            additions=12,
            deletions=3,
            patch=(
                "@@ -20,30 +21,40 @@\n"
                "+def _safe(raw):\n"
                "+    return raw\n"
                "-    stmt = select(Row).where(Row.user_id == user_id, Row.id == key("
            ),
        )
    )
    db.commit()
    db.refresh(pr)

    fb = client.post(
        f"/api/pull-requests/{pr.id}/feedback",
        json={"label": "false_positive", "note": "Single dev feedback only."},
        headers=owner_headers,
    )
    assert fb.status_code == 200

    evo = client.post(
        "/api/policies/evolution-runs",
        json={"repo_id": str(repo.id), "include_feedback": True},
        headers=owner_headers,
    )
    assert evo.status_code == 201
    data = evo.json()
    assert data["status"] == "rejected"
    rejected_id = data["candidate_policy_id"]
    assert rejected_id is not None

    assert client.get(f"/api/policies/{rejected_id}", headers=owner_headers).json()["status"] == "rejected"
    assert (
        client.post(f"/api/policies/{rejected_id}/canary", json={"traffic_percentage": 10}, headers=owner_headers).status_code
        == 409
    )
    assert client.post(f"/api/policies/{rejected_id}/activate", json={}, headers=owner_headers).status_code == 409


def test_canary_emergency_abort_no_candidate_hijack_and_strict_rollback_targets(policy_env) -> None:
    client, db = policy_env
    owner_headers = {"X-DevHelm-Role": "owner", "X-DevHelm-User": "owner-sm"}
    viewer_headers = {"X-DevHelm-Role": "viewer", "X-DevHelm-User": "viewer-sm"}

    # 1. Fresh repo: create candidate v1 then canary(50%) must bootstrap a separate ACTIVE baseline,
    # never hijacking v1 into 0% dead canary.
    repo = _create_repo(db, "example/canary-safety")
    cand_cfg = PolicyConfig(review_gate=ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=True))
    r_cand = client.post(
        "/api/policies",
        json={"repo_id": str(repo.id), "policy": cand_cfg.canonical_dict(), "notes": "first candidate"},
        headers=owner_headers,
    )
    assert r_cand.status_code == 201
    cand_id = r_cand.json()["id"]

    r_can = client.post(
        f"/api/policies/{cand_id}/canary",
        json={"traffic_percentage": 50},
        headers=owner_headers,
    )
    assert r_can.status_code == 200
    assert r_can.json()["status"] == "canary"

    active_info = client.get(
        "/api/policies/active",
        params={"repo_id": str(repo.id)},
        headers=viewer_headers,
    ).json()
    assert active_info["active_policy"] is not None
    assert active_info["active_policy"]["id"] != cand_id
    assert active_info["canary_policy"]["id"] == cand_id
    baseline_id = active_info["active_policy"]["id"]

    sources = {
        client.get(
            "/api/policies/active",
            params={"repo_id": str(repo.id), "routing_key": f"pr:{i}"},
            headers=viewer_headers,
        ).json()["resolved_source"]
        for i in range(40)
    }
    assert sources == {"active", "canary"}

    # 2. Emergency canary abort via POST /api/policies/rollback (no target) halts canary and keeps baseline ACTIVE.
    r_abort = client.post(
        "/api/policies/rollback",
        json={"repo_id": str(repo.id), "reason": "canary regression"},
        headers=owner_headers,
    )
    assert r_abort.status_code == 200
    assert r_abort.json()["id"] == baseline_id
    assert r_abort.json()["status"] == "active"
    assert client.get(f"/api/policies/{cand_id}", headers=viewer_headers).json()["status"] == "rolled_back"
    assert (
        client.get("/api/policies/active", params={"repo_id": str(repo.id)}, headers=viewer_headers).json()[
            "canary_policy"
        ]
        is None
    )

    # 3. Rollback cannot restore ROLLED_BACK or unactivated CANDIDATE versions (409 Conflict).
    assert (
        client.post(
            "/api/policies/rollback",
            json={"repo_id": str(repo.id), "target_version_id": cand_id, "reason": "illegal restore"},
            headers=owner_headers,
        ).status_code
        == 409
    )
    r_unact = client.post(
        "/api/policies",
        json={"repo_id": str(repo.id), "policy": cand_cfg.canonical_dict(), "notes": "never active"},
        headers=owner_headers,
    )
    unact_id = r_unact.json()["id"]
    assert (
        client.post(
            "/api/policies/rollback",
            json={"repo_id": str(repo.id), "target_version_id": unact_id, "reason": "illegal candidate"},
            headers=owner_headers,
        ).status_code
        == 409
    )

    # 4. Re-activating current active baseline while another canary is running returns that canary to CANDIDATE
    # (never ARCHIVED), so a subsequent rollback (no-target or explicit target) returns 409 and keeps baseline ACTIVE.
    assert (
        client.post(f"/api/policies/{unact_id}/canary", json={"traffic_percentage": 30}, headers=owner_headers).status_code
        == 200
    )
    r_react = client.post(f"/api/policies/{baseline_id}/activate", json={"note": "clear canary"}, headers=owner_headers)
    assert r_react.status_code == 200
    assert client.get(f"/api/policies/{unact_id}", headers=viewer_headers).json()["status"] == "candidate"
    assert (
        client.get("/api/policies/active", params={"repo_id": str(repo.id)}, headers=viewer_headers).json()[
            "canary_policy"
        ]
        is None
    )
    assert (
        client.post("/api/policies/rollback", json={"repo_id": str(repo.id), "reason": "no archived"}, headers=owner_headers).status_code
        == 409
    )
    assert (
        client.post(
            "/api/policies/rollback",
            json={"repo_id": str(repo.id), "target_version_id": unact_id, "reason": "never active"},
            headers=owner_headers,
        ).status_code
        == 409
    )
    assert client.get(f"/api/policies/{baseline_id}", headers=viewer_headers).json()["status"] == "active"

    # 5. Global policy inheritance returns consistent scope_key and non-null active_policy for repo without override.
    r_glob = client.post(
        "/api/policies",
        json={"policy": cand_cfg.canonical_dict(), "notes": "global active"},
        headers=owner_headers,
    )
    glob_id = r_glob.json()["id"]
    assert client.post(f"/api/policies/{glob_id}/activate", json={}, headers=owner_headers).status_code == 200
    inheriting_repo = _create_repo(db, "example/inherits-global")
    inh = client.get(
        "/api/policies/active",
        params={"repo_id": str(inheriting_repo.id)},
        headers=viewer_headers,
    ).json()
    assert inh["scope_key"] == "global"
    assert inh["resolved_source"] == "active"
    assert inh["resolved_policy_id"] == glob_id
    assert inh["active_policy"] is not None
    assert inh["active_policy"]["id"] == glob_id

    # 6. AuditLog recorded bootstrap, create, canary, activate, rollback, and denied actions.
    assert client.post("/api/policies", json={"policy": cand_cfg.canonical_dict()}, headers=viewer_headers).status_code == 403
    actions = {row.action for row in db.query(AuditLog).all()}
    assert {
        "policy.version.bootstrap",
        "policy.version.create",
        "policy.version.canary",
        "policy.version.activate",
        "policy.version.rollback",
        "permission.denied:settings:manage",
    } <= actions


@pytest.mark.asyncio
async def test_runtime_policy_wired_into_evals_chat_workflow_and_tool_budget(policy_env) -> None:
    client, db = policy_env
    owner_headers = {"X-DevHelm-Role": "owner", "X-DevHelm-User": "owner-wire"}
    repo = _create_repo(db, "example/runtime-wiring")

    pr = PullRequest(
        repo_id=repo.id,
        number=42,
        title="Refactor catalog SQL store",
        body="Per-row JSON decode guard.",
        state="open",
        author="contrib",
    )
    db.add(pr)
    db.flush()
    db.add(
        PRFile(
            pr_id=pr.id,
            filename="backend/app/persistence/catalog.py",
            status="modified",
            additions=16,
            deletions=4,
            patch=(
                "@@ -50,40 +51,60 @@\n"
                "+def _safe_decode(raw):\n"
                "+    return raw or {}\n"
                " def _load(session, user_id, key):\n"
                "-    stmt = select(Item).where(Item.user_id == user_id, Item.key == key.lower("
            ),
        )
    )
    db.add(
        PRFile(
            pr_id=pr.id,
            filename="backend/tests/test_catalog.py",
            status="added",
            additions=8,
            deletions=0,
            patch="@@ -1,0 +1,8 @@\n+def test_catalog():\n+    assert True\n",
        )
    )
    db.commit()
    db.refresh(pr)

    fb = client.post(
        f"/api/pull-requests/{pr.id}/feedback",
        json={"label": "false_positive", "note": "Truncated hunk false block."},
        headers=owner_headers,
    )
    assert fb.status_code == 200

    # Before activating evolved policy, pr-readiness eval fails on the feedback case.
    eval_before = client.post(
        "/api/evals/pr-readiness/run",
        json={"repo_id": str(repo.id), "include_feedback": True},
        headers=owner_headers,
    )
    assert eval_before.status_code == 200
    assert eval_before.json()["result"]["false_blocking_rate"] > 0.0

    # Activate policy with suppress_truncated_hunk_removal_fp=True and custom tool_budget.
    evolved_cfg = PolicyConfig(
        review_gate=ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=True),
        tool_budget=ToolRoutingBudgetPolicyConfig(
            upstream_max_retries=2,
            upstream_backoff_base_seconds=0.05,
            workflow_max_replan_rounds=3,
            tool_repeat_fuse_limit=1,
        ),
    )
    r_pol = client.post(
        "/api/policies",
        json={"repo_id": str(repo.id), "policy": evolved_cfg.canonical_dict()},
        headers=owner_headers,
    )
    assert r_pol.status_code == 201
    assert client.post(f"/api/policies/{r_pol.json()['id']}/activate", json={}, headers=owner_headers).status_code == 200

    # 1. POST /api/evals/pr-readiness/run now honors the active repo policy and passes with 0 false blocks.
    eval_after = client.post(
        "/api/evals/pr-readiness/run",
        json={"repo_id": str(repo.id), "include_feedback": True},
        headers=owner_headers,
    )
    assert eval_after.status_code == 200
    assert eval_after.json()["result"]["passed"] is True
    assert eval_after.json()["result"]["false_blocking_rate"] == 0.0

    # 2. Chat conversation tool analyze_pr and engineering workflow run_pr_task honor active review_gate + tool_budget.
    conv_tools = _build_conversation_tools(repo, None, db)
    chat_pr_out = await conv_tools["pr_review_agent.analyze_pr"]({}, {"repo_id": str(repo.id)})
    assert "权限或认证边界存在绕过风险" not in chat_pr_out["answer"]

    wf_context, task_runners = _build_engineering_workflow_runtime(repo, db, "审查 PR #42", {"repo_id": str(repo.id)})
    assert wf_context["tool_budget"]["workflow_max_replan_rounds"] == 3
    orchestrator = WorkflowOrchestrator(task_runners)
    assert orchestrator._max_replans(wf_context, allow_replan=True) == 3

    from app.schemas.workflow import WorkflowClaim, WorkflowSpec, WorkflowTask

    pr_task = WorkflowTask(
        id="t-pr",
        agent_name="pr_review_agent",
        task_type="pr_review",
        objective="Review PR #42",
        claim=WorkflowClaim(target_type="pull_request", target_id=str(pr.id), reason="review PR #42"),
    )
    spec = WorkflowSpec(workflow_id="wf-1", goal="Review PR #42", trigger_message="审查 PR #42", tasks=[pr_task])
    pr_wf_res = await task_runners["pr_review"](pr_task, spec, wf_context)
    assert pr_wf_res.output["blocking_findings"] == []

    # 3. ChatAgent honors tool_budget.tool_repeat_fuse_limit, WorkflowOrchestrator clamps max_replans to policy cap,
    # and _client_context strips spoofed policy keys including max_replans.
    stripped = _client_context(
        {"tool_budget": {"tool_repeat_fuse_limit": 6}, "review_policy": {}, "max_replans": 5, "ok": 1}
    )
    assert stripped == {"ok": 1}
    assert orchestrator._max_replans({**wf_context, "max_replans": 5}, allow_replan=True) == 3
    assert orchestrator._max_replans({"tool_budget": {"workflow_max_replan_rounds": 1}, "max_replans": 5}, allow_replan=True) == 1
    assert orchestrator._max_replans({"max_replans": 2}, allow_replan=True) == 2

    agent = ChatAgent(model=None)
    state = {
        "context": {"tool_budget": {"tool_repeat_fuse_limit": 1, "upstream_max_retries": 2, "upstream_backoff_base_seconds": 0.05}},
        "tool_name_map": {"t_a": "tool.a"},
        "tool_call_counts": {},
    }
    tc = [{"name": "t_a", "args": {"x": 1}, "id": "call-1"}]
    assert agent._repeated_tool_call(tc, state) is None  # type: ignore[arg-type]
    assert agent._repeated_tool_call(tc, state) is not None  # type: ignore[arg-type]
    assert agent._effective_tool_retry_budget(state) == (2, 0.05)  # type: ignore[arg-type]
