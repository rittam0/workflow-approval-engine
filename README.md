# Workflow Approval Engine

Suppose a support tool prepares a refund, but a teammate has to review it first.
The reviewer shouldn't have to click Approve again just because a downstream
service is slow. This project shows how to make the review durable and let a
worker handle delivery separately.

Try it with a proposed refund in the UI: submit a request, open its detail page,
and approve or reject it. Both decisions are final and logged. Approval queues
an event; rejection queues nothing.
The demo doesn't issue refunds or run proposed actions. It can POST a small
approval notification to a receiver you configure.

## Quick start

```bash
docker compose up -d --build
```

| Service | URL |
| --- | --- |
| Manual workflow UI | http://localhost:3000 |
| API and docs | http://localhost:8000 / http://localhost:8000/docs |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3001 |

Configuration is environment-driven; see [.env.example](.env.example).

## Architecture

```text
Manual UI / API client
          |
          v
     FastAPI API -> PostgreSQL transactional outbox -> worker -> execution result
                         |                              |
                         +---- audit / execution events+
```

The API locks a pending workflow and commits its approval state, audit entry,
and `execution_jobs` row together. Workers claim due rows with PostgreSQL
`FOR UPDATE SKIP LOCKED`. A worker that wakes up after its lease expires
can't start a delivery, even if no replacement has claimed the job yet. The
worker holds the job row lock while it calls the receiver: a slow request holds
a database transaction open, but doesn't hold up the reviewer. A unique key
prevents duplicate local result rows, not duplicate webhook deliveries. By
default, failed jobs retry after 1 and 2 seconds and are marked
`DEAD_LETTERED` on the third failed attempt.

## API

| Method | Endpoint | Description |
| --- | --- | --- |
| `POST` | `/workflows` | Create a pending workflow |
| `GET` | `/workflows` | List workflows, optionally by state |
| `GET` | `/workflows/{id}` | Workflow detail and decision audit trail |
| `POST` | `/workflows/{id}/approve` | Record a human approval |
| `POST` | `/workflows/{id}/reject` | Record a human rejection |
| `GET` | `/workflows/{id}/execution-job` | Read execution status and attempts |
| `POST` | `/ai-actions` | Submit an optional AI-proposed action for review |
| `GET` | `/ai-actions/{id}` | Read the proposal and server-owned risk evidence |
| `GET` | `/ai-actions/{id}/decision` | Read waiting, allowed, or denied status |

## Three-step failure demo

1. Create a workflow and copy its `id`:

   ```bash
   curl -sS -X POST http://localhost:8000/workflows \
     -H 'content-type: application/json' \
     -d '{"title":"Failure demo","owner_id":"alice"}'
   ```

2. Approve it with the harmless deterministic failure payload:

   ```bash
   curl -sS -X POST http://localhost:8000/workflows/WORKFLOW_ID/approve \
     -H 'content-type: application/json' \
     -d '{"actor_id":"bob","reason":"failure demo","simulate_failure":true}'
   ```

3. After about three seconds, inspect the terminal job (`attempt_count: 3`,
   `status: "DEAD_LETTERED"`) and worker metrics:

   ```bash
   curl -sS http://localhost:8000/workflows/WORKFLOW_ID/execution-job
   curl -sS http://localhost:9090/api/v1/query?query=execution_jobs_dead_lettered_total
   ```

## Optional approval webhook

Set `EXECUTION_WEBHOOK_URL` in the worker environment (or Compose `.env`)
to a trusted receiver. The worker POSTs a `workflow.approved` event containing
workflow and job IDs, with a stable `Idempotency-Key` header. Non-2xx responses
and connection errors trigger bounded retries. Redirects are disabled. No
proposal payload is transmitted. Without a URL, execution remains a local demo.

Delivery is attempted up to three times, not guaranteed or exactly-once: if a
receiver processes a request but the worker crashes before committing, the
receiver can see the same key again. Receivers must deduplicate it. Do not
expose this unauthenticated demo API to untrusted users.

## Verification

```bash
python -m pytest tests -v
cd frontend && npm run lint && npm run build
```

The PostgreSQL suite sends eight approvals at once through the HTTP endpoint,
then runs the worker and checks that one job completes. Other tests cover
transactional rollback, two-worker claiming,
bounded retries/dead-lettering, one local completion record, and the
existing AI-action decision guard. The execution tests also exercise expired
leases, stale worker claims, and a loopback HTTP receiver. CI runs the execution
suite against both SQLite and PostgreSQL; locally set `TEST_POSTGRES_URL` to
enable the isolated PostgreSQL cases.

## Benchmark

The benchmark measures create, approval, worker execution, and terminal job
status at concurrency 1, 5, 10, 20, and 40:

```bash
python scripts/benchmark_api.py --base-url http://localhost:8000 --count 200
```

Measured PostgreSQL/Docker results are recorded in
[docs/benchmark.md](docs/benchmark.md). Runs create durable records.

## Observability

Existing workflow, AI-action, and HTTP metrics are preserved. The worker
exposes counters for completed, retried, and dead-lettered jobs plus a
queue-depth gauge on its internal `:8001/metrics` endpoint; Prometheus scrapes
both API and worker.

## Known limitations

- Authentication and authorization are intentionally out of scope; IDs are
  supplied as plain strings.
- The AI decision endpoint is a control-plane guard; connected callers must
  honor its result.
- Schema creation uses SQLAlchemy metadata rather than a migration framework.
- Without a configured webhook, the executor only records a local result.
  The optional webhook delivers approval notifications; it does not execute
  the AI proposal itself or guarantee exactly-once external effects.
