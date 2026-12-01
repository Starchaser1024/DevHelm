from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.models import Base, PRFile, PullRequest, Repository
from app.db.session import get_db
from app.main import create_app
from app.schemas.policy_evolution import PolicyConfig, ReviewGatePolicyConfig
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
