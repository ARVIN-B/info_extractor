# Business Discovery v4

The web lane connects to the separately deployed Business Discovery service. Info Extractor owns the global target because Neshan, Balad, Emalls, and web results contribute to one job.

## Configuration

Set these values for Django and every Celery worker:

```dotenv
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=https://your-private-endpoint
BUSINESS_DISCOVERY_API_KEY=your-private-token
BUSINESS_DISCOVERY_CONNECT_TIMEOUT=10
BUSINESS_DISCOVERY_READ_TIMEOUT=45
BUSINESS_DISCOVERY_MAX_RECONNECTS=5
```

The API key stays in deployment secrets or the ignored `.env`. Requests use Bearer authentication; credentials are not stored in checkpoints, diagnostics, or logs.

## Job and URL approval flow

Info Extractor sends `POST /v1/discover` with `keyword`, `province`, and `count: null`. The idempotency key is derived from the local SearchJob ID, so a worker restart resumes the same remote job. Returned events, status, result, stop, and per-URL decision URLs must match the configured origin.

For every `url_completed` SSE event, including empty results and crawl errors, the lane processes `data.results` and sends a raw JSON Boolean to the returned `decision_url`. It sends `true` while the shared unique-mobile target is unmet and the local job is active, otherwise `false`. The decision ID, URL, Boolean, and event ID are saved before sending. A lost response retries the same Boolean and ID; SSE `Last-Event-ID` advances only after delivery succeeds. A pending decision is replayed from its checkpoint after recovery. Legacy `url_results_found` is not used to count contacts.

If a deployed v4 event includes `decision_id` but omits the redundant `decision_url`, the adapter constructs the documented `/v1/jobs/{job_id}/decisions/{decision_id}` route and applies the same origin validation. If both fields are missing, it reports that event field explicitly.

SSE reconnects use the last committed event ID. When MCP reaches the target while the web lane is waiting, the stop monitor requests a remote graceful stop. The lane continues to a terminal event and reconciles the final result; all writes still pass through the exact target guard.

## Empty web searches and diagnostics

The web lane's `request_count` counts HTTP calls from Info Extractor to the Business Discovery API (job creation, event stream/reconnects, decisions, status, stop, and final result). It does **not** count the remote service's SearXNG HTTP requests. A low number in this UI therefore does not prove that SearXNG only received that many queries.

The adapter retains a bounded, allow-listed summary of the terminal SSE event and final response: completion reason, discovered/processed/successful page counts, query/batch counters when supplied, and up to ten warnings/errors. It never copies result rows or credentials into this diagnostic summary. When the remote job completes with no records, the source card explains whether no candidate websites were discovered or pages were crawled without a valid mobile number. A normal `search_exhausted` completion remains completed, but is no longer presented without an explanation.

In the currently inspected `business-discovery` main branch, `JobManager._queries_for()` asks for up to 64 query variants, while `search_query_for_round()` currently generates only three distinct strings (base, phone-contact, and official-site variants). The resulting search space may therefore be much narrower than the 64-variant loop suggests. This is an external service search-strategy limitation; changing Info Extractor cannot add remote SearXNG queries. Increase and test the distinct query strategy in the Business Discovery repository, then deploy that service separately. The remote service currently does not report all SearXNG page requests in its public job summary, so detailed per-query search counts require an API-side change as well.

## Shared target and completion

The target counts unique valid Iranian mobiles in `JobContact`, normalized to `09XXXXXXXXX`. Writes from all four lanes are serialized per job, recheck the current count inside a transaction, and reject a new contact after the requested number. Duplicate numbers remain deduplicated. Business and evidence records can still retain source context. A job completes successfully only at its requested count; otherwise it reports partial/failure when all sources are exhausted or permanently unavailable.

## MCP cooldowns and recovery

Neshan, Balad, and Emalls run independently. A recoverable rate limit or temporary network error saves the current query/page/record/detail checkpoint and a cooldown. Other lanes continue. After the cooldown, Celery requeues the job and only due lanes; completed lanes stay completed. Repeated limits create repeated durable waits. Permanent configuration, authentication, and schema errors fail only their own lane.

`SEARCH_PAGES_PER_BATCH` controls resumable page batch size, not a total page quota. Provider-declared page ranges remain authoritative; repeated pages are detected to avoid loops. Detail retries resume at the affected record. The periodic recovery task runs every 30 seconds and does not hold a worker during long cooldowns.

## Validation and operations

Run local regression tests without production discovery calls:

```bash
python manage.py test leads
python manage.py check
python manage.py makemigrations --check --dry-run
```

Apply database updates with `python manage.py migrate`, then run both the web process and Celery worker/beat with matching settings. If using `filesystem://` as the Celery broker, start the worker separately.
