"""Focused transactional outbox and worker coordination tests."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Barrier, Thread
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from app import execution, service, worker
from app.database import Base, get_db
from app.execution import DEAD_LETTERED, claim_next_job, process_claimed_job
from app.models import AuditLog, ExecutionEvent, ExecutionJob, ExecutionResult, Workflow
from app.routers.workflows import router as workflows_router


@pytest.fixture(params=["sqlite", "postgresql"])
def sessions(tmp_path, request, monkeypatch):
    monkeypatch.delenv("EXECUTION_WEBHOOK_URL", raising=False)
    admin = None
    if request.param == "postgresql":
        url = os.environ.get("TEST_POSTGRES_URL")
        if not url:
            pytest.skip("Set TEST_POSTGRES_URL for PostgreSQL integration tests")
        # Isolate each test in a uniquely named schema, never drop existing tables.
        schema = "test_" + uuid.uuid4().hex
        admin = create_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine(
            f"sqlite:///{tmp_path / 'execution.db'}",
            connect_args={"check_same_thread": False, "timeout": 10},
        )
    try:
        Base.metadata.create_all(engine)
        yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    finally:
        engine.dispose()
        if admin is not None:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


def approve(factory, simulate_failure=False):
    with factory() as db:
        workflow = service.create_workflow(db, "Execute me", None, "owner")
        workflow_id = workflow.id
        service.transition_workflow(
            db,
            workflow_id,
            "approve",
            "approver",
            simulate_failure=simulate_failure,
        )
        return workflow_id


def test_approval_state_audit_and_job_are_atomic(sessions):
    with sessions() as db:
        workflow = service.create_workflow(db, "Atomic", None, "owner")
        workflow_id = workflow.id

        @event.listens_for(db, "before_commit", once=True)
        def fail_commit(_session):
            raise RuntimeError("forced commit failure")

        with pytest.raises(RuntimeError, match="forced commit failure"):
            service.transition_workflow(db, workflow_id, "approve", "approver")
        db.rollback()

    with sessions() as db:
        assert db.get(Workflow, workflow_id).state == "PENDING"
        assert db.query(AuditLog).filter_by(workflow_id=workflow_id).count() == 1
        assert db.query(ExecutionJob).filter_by(workflow_id=workflow_id).count() == 0


def test_concurrent_http_approvals_enqueue_one_job(sessions, monkeypatch):
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Workflow row locking requires PostgreSQL")

    def test_db():
        with sessions() as db:
            yield db

    api = FastAPI()
    api.include_router(workflows_router)
    api.dependency_overrides[get_db] = test_db
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    start = Barrier(8)

    with TestClient(api) as client:
        created = client.post("/workflows", json={"title": "Review refund", "owner_id": "support"})
        assert created.status_code == 201
        workflow_id = created.json()["id"]
        path = f"/workflows/{workflow_id}"

        def approve_at_once(index):
            start.wait(timeout=10)
            return client.post(f"{path}/approve", json={"actor_id": f"reviewer-{index}"}).status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sorted(pool.map(approve_at_once, range(8))) == [200] + [409] * 7

        assert len(client.get(path).json()["audit_entries"]) == 2
        assert client.get(f"{path}/execution-job").json()["status"] == "PENDING"
        assert worker.run_once() == "completed"
        assert worker.run_once() == "idle"
        assert client.get(f"{path}/execution-job").json()["status"] == "COMPLETED"

    with sessions() as db:
        key = uuid.UUID(workflow_id)
        assert db.query(ExecutionJob).filter_by(workflow_id=key).count() == 1
        assert db.query(ExecutionResult).filter_by(workflow_id=key).count() == 1


def test_two_workers_cannot_claim_or_execute_one_job_twice(sessions):
    workflow_id = approve(sessions)

    def claim():
        with sessions() as db:
            return claim_next_job(db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _index: claim(), range(2)))

    claimed = [item for item in claims if item is not None]
    assert len(claimed) == 1

    with sessions() as db:
        assert process_claimed_job(db, claimed[0]) == "completed"
    with sessions() as db:
        assert process_claimed_job(db, claimed[0]) == "skipped"
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 1


def test_failure_retries_then_dead_letters(sessions):
    workflow_id = approve(sessions, simulate_failure=True)
    outcomes = []

    for _attempt in range(3):
        with sessions() as db:
            claimed = claim_next_job(db)
        assert claimed is not None
        with sessions() as db:
            outcomes.append(process_claimed_job(db, claimed, backoff_base_seconds=0))

    assert outcomes == ["retried", "retried", "dead_lettered"]
    with sessions() as db:
        job = db.query(ExecutionJob).filter_by(workflow_id=workflow_id).one()
        assert job.status == DEAD_LETTERED
        assert job.attempt_count == 3
        assert "simulated downstream failure" in job.last_error
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 0
        assert (
            db.query(ExecutionEvent)
            .filter_by(job_id=job.id, event_type="RETRY_SCHEDULED")
            .count()
            == 2
        )
        assert (
            db.query(ExecutionEvent)
            .filter_by(job_id=job.id, event_type="DEAD_LETTERED")
            .count()
            == 1
        )


def test_success_completes_once(sessions):
    workflow_id = approve(sessions)
    with sessions() as db:
        claimed = claim_next_job(db)
    assert claimed is not None

    with sessions() as db:
        assert process_claimed_job(db, claimed) == "completed"
    with sessions() as db:
        assert process_claimed_job(db, claimed) == "skipped"
        job = db.query(ExecutionJob).filter_by(workflow_id=workflow_id).one()
        assert job.status == "COMPLETED"
        assert job.attempt_count == 1
        assert job.completed_at is not None
        assert db.query(ExecutionResult).filter_by(job_id=job.id).count() == 1
        assert (
            db.query(ExecutionEvent)
            .filter_by(job_id=job.id, event_type="COMPLETED")
            .count()
            == 1
        )


def test_expired_claims_exhaust_attempt_budget(sessions):
    workflow_id = approve(sessions)
    claims = []
    for _attempt in range(3):
        with sessions() as db:
            claimed = claim_next_job(db, lease_seconds=0)
            assert claimed is not None
            claims.append(claimed)
    with sessions() as db:
        assert claim_next_job(db) is None
    with sessions() as db:
        job = db.query(ExecutionJob).filter_by(workflow_id=workflow_id).one()
        assert job.status == DEAD_LETTERED
        assert job.attempt_count == 3
        assert job.claim_token is None
        assert db.query(ExecutionEvent).filter_by(
            job_id=job.id, event_type="DEAD_LETTERED"
        ).count() == 1
        for claimed in claims:
            assert process_claimed_job(db, claimed) == "skipped"
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 0


def test_expired_worker_cannot_start_before_job_is_reclaimed(sessions, monkeypatch):
    workflow_id = approve(sessions)
    started = []
    monkeypatch.setattr(execution, "_execute_downstream", lambda job: started.append(job.id))

    with sessions() as db:
        expired = claim_next_job(db, lease_seconds=0)
    assert expired is not None

    with sessions() as db:
        assert process_claimed_job(db, expired) == "skipped"
        assert not started
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 0

    with sessions() as db:
        fresh = claim_next_job(db)
    assert fresh is not None and fresh.claim_token != expired.claim_token
    with sessions() as db:
        assert process_claimed_job(db, fresh) == "completed"
        assert started == [fresh.id]
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 1


def test_reclaimed_job_rejects_stale_worker(sessions):
    workflow_id = approve(sessions)
    with sessions() as db:
        stale = claim_next_job(db, lease_seconds=0)
    with sessions() as db:
        fresh = claim_next_job(db)
    assert stale.id == fresh.id
    assert stale.claim_token != fresh.claim_token
    with sessions() as db:
        assert process_claimed_job(db, stale) == "skipped"
        assert process_claimed_job(db, fresh) == "completed"
        assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 1


def test_webhook_retries_with_stable_idempotency_key(sessions, monkeypatch):
    deliveries = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            deliveries.append((self.headers["Idempotency-Key"], body))
            self.send_response(503 if len(deliveries) == 1 else 204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("EXECUTION_WEBHOOK_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        workflow_id = approve(sessions)
        for expected in ("retried", "completed"):
            with sessions() as db:
                claimed = claim_next_job(db)
            with sessions() as db:
                assert process_claimed_job(db, claimed, backoff_base_seconds=0) == expected
        assert len(deliveries) == 2
        assert deliveries[0] == deliveries[1]
        assert deliveries[0][1]["workflow_id"] == str(workflow_id)
        assert deliveries[0][1]["event"] == "workflow.approved"
        with sessions() as db:
            assert db.query(ExecutionResult).filter_by(workflow_id=workflow_id).count() == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
