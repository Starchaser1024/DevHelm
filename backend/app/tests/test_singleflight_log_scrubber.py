from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import AnalysisResult, BackgroundJob, Base, JobStatus, Repository, SingleflightGroup
from app.db.session import configure_sqlite_engine
from app.services.fencing import advance_pr_head_and_supersede
from app.services.log_fingerprint import scrub_log_text
from app.services.singleflight import (
    acquire_or_join_singleflight,
    complete_singleflight_leader_and_fanout,
    fail_singleflight_leader_and_release_followers,
    get_singleflight_metrics,
)


def test_deterministic_log_scrubber_normalizes_volatile_noise_to_same_fingerprint() -> None:
    log_pr_1 = (
        "\x1b[31m2026-12-01T10:01:02.123Z\x1b[0m [pid 10421] PR #11 running in "
        "/runner/_work/acme/service/tests\n"
        "2026-12-01T10:01:04.456Z ERROR ConnectionError: dial tcp 127.0.0.1:51234 refused "
        "(req=550e8400-e29b-41d4-a716-446655440000 obj=0x7f9a8b1c2d30 in 12.45s)\n"
        "Traceback (most recent call last):\n"
        '  File "/tmp/pytest-of-ci/pytest-42/test_db0/conftest.py", line 18, in connect\n'
        "    raise RuntimeError('docker registry mirror returned status 503')\n"
    )
    log_pr_2 = (
        "2026-12-01T10:05:59.987Z [pid 88912] PR #204 running in "
        "/github/workspace/tests\n"
        "2026-12-01T10:06:01.001Z ERROR ConnectionError: dial tcp 127.0.0.1:60991 refused "
        "(req=123e4567-e89b-12d3-a456-426614174000 obj=0x10a2b3c4d5e6 in 3.02s)\n"
        "Traceback (most recent call last):\n"
        '  File "/tmp/pytest-of-runner/pytest-99/test_db0/conftest.py", line 18, in connect\n'
        "    raise RuntimeError('docker registry mirror returned status 503')\n"
    )
    different_error = (
        "2026-12-01T10:06:01.001Z ERROR SyntaxError: invalid syntax in app/parser.py:99\n"
    )

    s1 = scrub_log_text(log_pr_1)
    s2 = scrub_log_text(log_pr_2)
    s3 = scrub_log_text(different_error)

    assert s1.fingerprint == s2.fingerprint
    assert s1.canonical_signature == s2.canonical_signature
    assert s1.fingerprint != s3.fingerprint
    assert "550e8400" not in s1.canonical_signature
    assert "0x7f9a8b1c2d30" not in s1.canonical_signature


def test_singleflight_concurrent_election_fanout_fencing_and_leader_retry(tmp_path: Path) -> None:
    db_file = tmp_path / "sf_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False, "timeout": 15})
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    try:
        with session_factory() as db:
            repo = Repository(owner="acme", name="svc", full_name="acme/svc")
            db.add(repo)
            db.flush()
            repo_id = repo.id

            job_ids: list[uuid.UUID] = []
            for pr_num in range(1, 13):
                decision = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=pr_num, head_sha=f"sha-{pr_num}")
                job = BackgroundJob(
                    repo_id=repo_id,
                    job_type="ci_failure_triage",
                    pr_number=pr_num,
                    head_sha=f"sha-{pr_num}",
                    fencing_token=decision.fencing_token,
                    status=JobStatus.RUNNING,
                )
                db.add(job)
                db.flush()
                job_ids.append(job.id)
            db.commit()

        scrubbed = scrub_log_text("ERROR RuntimeError: registry mirror 503\n")

        def _acquire(job_id: uuid.UUID):
            with session_factory() as db:
                job = db.get(BackgroundJob, job_id)
                return job_id, acquire_or_join_singleflight(
                    db,
                    job=job,
                    fingerprint=scrubbed.fingerprint,
                    canonical_signature=scrubbed.canonical_signature,
                    window_seconds=300,
                )

        with ThreadPoolExecutor(max_workers=6) as pool:
            acquisitions = list(pool.map(_acquire, job_ids))

        leaders = [(jid, acq) for jid, acq in acquisitions if acq.role == "leader"]
        followers = [(jid, acq) for jid, acq in acquisitions if acq.role == "follower_wait"]
        assert len(leaders) == 1
        assert len(followers) == 11
        leader_id, leader_acq = leaders[0]

        # Reclaimed leader retrying its own job must still acquire leader role without deadlocking.
        with session_factory() as db:
            leader_job = db.get(BackgroundJob, leader_id)
            retry_acq = acquire_or_join_singleflight(
                db,
                job=leader_job,
                fingerprint=scrubbed.fingerprint,
                canonical_signature=scrubbed.canonical_signature,
                window_seconds=300,
            )
            assert retry_acq.role == "leader"
            assert retry_acq.group_id == leader_acq.group_id

            # Supersede one follower's PR while leader and remaining 10 followers remain valid.
            superseded_follower_id = followers[0][0]
            superseded_follower = db.get(BackgroundJob, superseded_follower_id)
            advance_pr_head_and_supersede(
                db,
                repo_id=repo_id,
                pr_number=superseded_follower.pr_number,
                head_sha="sha-follower-v2",
            )
            db.commit()

            outcome = complete_singleflight_leader_and_fanout(
                db,
                leader_job=leader_job,
                group_id=leader_acq.group_id,
                result_json={"root_cause": "Shared registry mirror 503", "failure_type": "dependency"},
                model_name="mock-llm",
            )
            assert outcome.leader_completed is True
            assert outcome.leader_superseded is False
            assert outcome.followers_completed == 10
            assert outcome.followers_superseded == 0

            # A late arrival within the window hits the completed cache immediately.
            late_dec = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=99, head_sha="sha-99")
            late_job = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=99,
                head_sha="sha-99",
                fencing_token=late_dec.fencing_token,
                status=JobStatus.RUNNING,
            )
            db.add(late_job)
            db.commit()

            late_acq = acquire_or_join_singleflight(
                db,
                job=late_job,
                fingerprint=scrubbed.fingerprint,
                canonical_signature=scrubbed.canonical_signature,
                window_seconds=300,
            )
            assert late_acq.role == "follower_cached"
            assert late_acq.result_json["root_cause"] == "Shared registry mirror 503"

            metrics = get_singleflight_metrics(db)
            assert metrics["total_groups"] == 1
            assert metrics["completed_groups"] == 1
            assert metrics["total_hits"] == 13
            assert metrics["saved_llm_calls"] == 11
            assert db.query(AnalysisResult).count() == 11
    finally:
        engine.dispose()


def test_singleflight_leader_failure_releases_waiting_followers() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        repo = Repository(owner="acme", name="svc", full_name="acme/svc")
        db.add(repo)
        db.flush()

        leader = BackgroundJob(repo_id=repo.id, job_type="ci_failure_triage", status=JobStatus.RUNNING)
        follower = BackgroundJob(repo_id=repo.id, job_type="ci_failure_triage", status=JobStatus.RUNNING)
        db.add_all([leader, follower])
        db.commit()

        acq_l = acquire_or_join_singleflight(db, job=leader, fingerprint="fp-fail", canonical_signature="boom")
        acq_f = acquire_or_join_singleflight(db, job=follower, fingerprint="fp-fail", canonical_signature="boom")
        assert acq_l.role == "leader"
        assert acq_f.role == "follower_wait"

        released = fail_singleflight_leader_and_release_followers(
            db,
            group_id=acq_l.group_id,
            error_message="upstream 500",
        )
        assert released == 1
        db.refresh(follower)
        assert follower.status == JobStatus.QUEUED
        assert follower.singleflight_group_id is None
        group = db.get(SingleflightGroup, acq_l.group_id)
        assert group.status == "failed"

        # Released follower can now elect itself as the new leader in the same bucket.
        follower.status = JobStatus.RUNNING
        db.commit()
        re_acq = acquire_or_join_singleflight(db, job=follower, fingerprint="fp-fail", canonical_signature="boom")
        assert re_acq.role == "leader"
    finally:
        db.close()
        engine.dispose()
