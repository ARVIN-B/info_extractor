# Business Discovery API v3

The web lane connects to the separately deployed Business Discovery service. Info Extractor owns the requested unique-mobile target shared by Neshan, Balad, Emalls, and web. Business Discovery always receives `count: null`; it must search until exhaustion or until Info asks it to stop.

## Configuration

Set these values for the Django web process and every Celery worker:

```dotenv
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=https://your-private-endpoint
BUSINESS_DISCOVERY_API_KEY=your-private-token
BUSINESS_DISCOVERY_CONNECT_TIMEOUT=10
BUSINESS_DISCOVERY_READ_TIMEOUT=45
```

The base URL is the service origin without `/v1`. The API key remains in deployment secrets or the ignored `.env`; it is sent as a Bearer token and is not written into checkpoints, diagnostics, or logs. The service sends heartbeat comments about every 15 seconds, so the read timeout must stay above that interval.

## Create and resume a job

Info sends `POST /v1/discover` with the local job's keyword and location, `count: null`, and a deterministic `Idempotency-Key`. A worker retry therefore resolves to the same remote job. The API response uses `schema_version: 3`; the remote storage model's `job_model_version: 5` is a separate internal value. Returned event, status, result, and stop URLs are validated against the configured origin.

The remote job ID and last successfully processed SSE event ID are stored in `SourceExecution.checkpoint["business_discovery"]`. On reconnect, Info sends `Last-Event-ID`. Each event is persisted before its cursor is committed. Normalized phone hashes make repeated `number_found`, `url_completed`, and final-result records idempotent without storing phone collections in diagnostics.

## Automatic events and shared target

The v3 service searches in batches and crawls candidate URLs sequentially without waiting for per-URL approval. It emits `number_found` as each new unique number is durably recorded remotely. Info reads the record from `data.result`, validates and normalizes its Iranian mobile, and passes it through `persist_job_contact()`. That shared database-backed function is the sole owner of local deduplication and exact target enforcement.

`url_completed` follows when a candidate finishes. Its `data.results` aggregate is processed idempotently for compatibility and reconciliation; it never triggers a Boolean decision on API v3. Empty results and crawl errors are valid completion events. The final result endpoint is fetched only after a terminal event or terminal status and is reconciled through the same persistence path.

When the global target is reached or the local user cancels, Info calls `POST /v1/jobs/{job_id}/stop`. HTTP `202` with `stop_requested: true` only acknowledges the stop request; Info continues reading SSE/status until a terminal state arrives. A `queued` status is nonterminal and means the remote job is waiting its turn. Heartbeat comments do not complete the job. Info preserves already received records and reconciles the final `/result` response. A target-triggered stop maps to the source `stopped` state; local cancellation maps to `cancelled`, and other stop reasons are retained in diagnostics.

Temporary connection failures, HTTP `429`, and `5xx` responses retry with exponential backoff, honoring `Retry-After` when provided. Retries do not stop after a fixed reconnect count. `401`/`403` and other permanent client errors are treated as configuration/API errors. Stop-request retry state and the remote job ID are checkpointed independently of SSE reconnects, so a worker restart can resume tracking or repeat an unacknowledged stop safely.

## Legacy checkpoint handling

Existing v4 checkpoints may contain `pending_decision`. A saved `true` means the old worker already persisted that URL's aggregate results, so Info clears the obsolete decision and commits its event cursor without posting a Boolean. A saved `false` is translated to the dedicated stop endpoint first; only after the stop succeeds does Info clear the pending decision and advance the cursor. If stop fails, the pending checkpoint remains available for retry. No database migration is needed.

No URL event sends a Boolean decision. A legacy pending `true` decision is retired with its cursor; a pending `false` is translated to the dedicated stop endpoint.

## Memory pressure and diagnostics

Business Discovery owns its soft Linux host/cgroup memory guard. A `paused_memory` stage or phase is nonterminal; Info keeps the lane active and continues waiting for SSE heartbeats or reconnects. Info does not implement a second memory guard.

The source diagnostics retain a bounded allow-list of stage/phase, batch and URL counts, query/search counters, retry and checkpoint times, warnings/errors, and memory-pause metrics. They do not retain authorization data or full result arrays. `request_count` counts HTTP requests from Info to Business Discovery only; SearXNG and Firecrawl requests happen inside the remote service.

## Validation and operations

Run the local tests without production discovery calls:

```bash
python manage.py test leads
python manage.py check
python manage.py makemigrations --check --dry-run
```

Use the same configuration for the web process and Celery workers. If using `filesystem://` as the broker, run a separate Celery worker. No database migration is required for this API update.
