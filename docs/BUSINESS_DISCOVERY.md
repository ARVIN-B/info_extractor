# Business Discovery API v2

The web lane uses the Remote Business Discovery API as one of the four concurrent sources. When enabled, it replaces SearXNG/Firecrawl for that lane; a remote failure does not silently start a second crawler. Setting `BUSINESS_DISCOVERY_ENABLED=False` keeps the existing local fallback available.

## Configuration

Set these values for the Django process and every Celery worker:

```dotenv
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=https://your-private-endpoint
BUSINESS_DISCOVERY_API_KEY=your-private-token
BUSINESS_DISCOVERY_CONNECT_TIMEOUT=10
BUSINESS_DISCOVERY_READ_TIMEOUT=45
BUSINESS_DISCOVERY_MAX_RECONNECTS=5
```

Keep the API key in the ignored `.env` or deployment secret configuration. Do not expose the service or bearer token over public plain HTTP; use HTTPS or a private authenticated tunnel.

## API and result behavior

The adapter creates jobs with `POST /v1/discover` using `keyword`, `province`, and `count: null`. An idempotency key derived from the local search job prevents duplicate remote jobs after a worker restart. The returned events/status/result/stop URLs are constrained to the configured origin.

SSE is resumed with durable `Last-Event-ID`. The adapter consumes `url_results_found` and validates every flat `data.results` entry (`number`, `source_url`, `website_url`, `page_title`, `page_description`). It preserves the exact source page URL as evidence and keeps the website root separate. Replayed records are safe because local contacts are uniquely constrained by normalized mobile number.

The global target is shared with Neshan, Balad, and Emalls. When any source reaches it, no new provider request is started, but already-returned MCP pages and complete URL result batches are persisted in full. This may exceed the requested count by design. The web lane then calls the remote stop endpoint and continues SSE until a terminal event, then fetches the authoritative final result. A lightweight monitor also requests stop if an MCP lane reaches the target while SSE is waiting for an event. Manual cancellation follows the same graceful remote stop path and does not terminate the worker mid-request.

`SourceExecution` persists the remote job ID, last SSE event ID, progress counters, and stop state for worker recovery. API keys are never copied into checkpoints or diagnostics. Source request counts use an integer field to avoid the former small-integer ceiling. Celery refreshes a job heartbeat while the four lanes are working, so stale-job recovery does not mistake a legitimately long search for a dead worker.

## MCP and pagination behavior

Neshan, Balad, and Emalls run as independent workers alongside the web lane. The application no longer reserves a fair share of records or imposes total/per-source MCP call/page quotas. Pagination follows the provider's declared page range when one exists; an unbounded page schema continues until the provider returns a short/empty page. Provider request limits, rate limits, retry bounds, and MCP maximum page sizes remain in force. `SEARCH_PAGES_PER_BATCH` controls checkpoint granularity only; it is not a total page limit.

## Validation

All regression tests use mocked HTTP/SSE and MCP behavior; no production discovery calls are part of tests:

```bash
python manage.py test leads.test_business_discovery
python manage.py check
python manage.py makemigrations --check --dry-run
```

Apply migrations during deployment with `python manage.py migrate`, then restart web and Celery worker processes with matching environment configuration.
