# Task: Integrate the Remote Business Discovery API into info_extractor

Repository: https://github.com/ARVIN-B/info_extractor

Work directly in the existing project. First inspect the current architecture and implementation, then implement and test the integration. Do not merely provide a plan or example code.

## 1. Remote API

Connect the project to this existing, publicly accessible Business Discovery service:

- Base URL: `http://195.248.240.152:8091`
- Authentication: Bearer token in the `Authorization` header.
- Create job: `POST /v1/discover`
- SSE events: `GET /v1/jobs/{job_id}/events`
- Job status: `GET /v1/jobs/{job_id}`
- Final result: `GET /v1/jobs/{job_id}/result`

The API key value to use is:

`[provided separately; stored only in the ignored local .env]`

Store this value locally in the project's `.env` using the dedicated variable:

`BUSINESS_DISCOVERY_API_KEY`

Do not hardcode this key in Python source code, templates, tests, documentation, or `.env.example`. The `.env` file is already excluded by `.gitignore`. Preserve all existing `.env` settings when modifying it.

## 2. Existing project architecture

The current Django application has four parallel search lanes:

- `neshan`
- `balad`
- `emalls`
- `web`

The main orchestration is in `leads/tasks.py`, in `run_search_job`. It runs the four lanes concurrently using `ThreadPoolExecutor`.

The current `web` lane is implemented in `leads/web_search.py`, through `run_web_lane()`, and uses SearXNG and Firecrawl.

Replace the implementation behind the existing `web` lane with the remote Business Discovery provider when the new integration is enabled.

Important:
- Keep the existing internal source name `web`.
- Keep the existing `SourceExecution` and `JobContact` data models.
- Do not create an unnecessary fifth search lane.
- Do not modify the existing Neshan, Balad, or eMalls implementations.
- Preserve the current local SearXNG/Firecrawl implementation as an optional fallback when remote integration is disabled.
- Do not run both remote Business Discovery and local SearXNG/Firecrawl simultaneously for the same web lane.

## 3. Configuration

Add these settings to `config/settings.py` and `.env.example`:

```env
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=http://195.248.240.152:8091
BUSINESS_DISCOVERY_API_KEY=
BUSINESS_DISCOVERY_CONNECT_TIMEOUT=10
BUSINESS_DISCOVERY_READ_TIMEOUT=45
BUSINESS_DISCOVERY_MAX_RECONNECTS=5
```

Read values from environment variables, following the existing settings conventions.

For the local `.env`, add or update:

```env
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=http://195.248.240.152:8091
BUSINESS_DISCOVERY_API_KEY=[provided separately; stored only in the ignored local .env]
```

Do not overwrite unrelated environment settings.

The remote provider should be used whenever `BUSINESS_DISCOVERY_ENABLED=True`. When disabled, the existing local web search implementation should continue to work as before.

## 4. Create the remote API client

Prefer a dedicated module such as:

`leads/business_discovery.py`

Use the existing `httpx` dependency and synchronous HTTP streaming, because the current Celery task and `run_web_lane()` are synchronous.

### Create a remote job

Send:

```http
POST /v1/discover
Authorization: Bearer <BUSINESS_DISCOVERY_API_KEY>
Content-Type: application/json
```

JSON body:

```json
{
  "keyword": "mobile phone shops",
  "province": "اصفهان",
  "count": 5
}
```

Map the request fields as follows:

- `keyword`: `job.trade_name`
- `province`: `job.geographic_scope_name`, or `ایران` for nationwide searches.
- `count`: derive from `job.requested_phone_count`, clamped to the remote API's supported range of 1 to 100.

Important semantic difference:

The remote API's `count` means the target number of successful websites, NOT the exact number of mobile phone numbers.

One website may return multiple mobile numbers. Therefore:
- Never assume remote `count` equals the number of contacts.
- Enforce the local `job.requested_phone_count` limit when saving contacts.
- Do not insert more contacts than the user's requested target.
- Continue consuming the remote event stream until the remote job reaches a terminal state, even if the local target has already been reached. The remote API does not currently expose a cancellation endpoint.
- Document this difference clearly.

The create response returns a `job_id` and relative URLs such as `events_url`, `status_url`, and `result_url`. Use the returned URLs rather than hardcoding job IDs or reconstructing paths unnecessarily.

## 5. Real-time SSE processing — critical requirement

This is the most important part of the integration.

The remote API uses Server-Sent Events (SSE). Each website is processed independently, and the API publishes events as soon as processing finishes.

The client must consume the SSE stream incrementally.

Example event:

```text
id: 7
event: website_completed
data: {"website_url":"https://example.com/","status":"completed","result":{"website_url":"https://example.com/","mobile_numbers":[{"number":"09123456789","source_url":"https://example.com/contact"}]}}

```

Important event types include:

- `job_started`
- `progress`
- `round_started`
- `search_completed`
- `website_started`
- `website_completed`
- `warning`
- `round_completed`
- `job_completed`
- `job_failed`

A `website_completed` event may contain a `result` object. It may also have no `result` when that website produced no new mobile numbers.

For every `website_completed` event containing a result:

1. Parse `result.mobile_numbers`.
2. Process every returned number immediately.
3. Normalize and validate the Iranian mobile number using the project's existing normalization utilities.
4. Persist the contact in the Django database immediately.
5. Do not wait for the entire remote job to finish.
6. Preserve the unique-phone constraint and deduplication behavior.
7. Update source execution statistics.

The event structure is:

```json
{
  "website_url": "https://example.com/",
  "mobile_numbers": [
    {
      "number": "09123456789",
      "source_url": "https://example.com/contact"
    }
  ]
}
```

Use the following mapping when persisting a `JobContact`:

- `normalized_number`: normalized mobile number
- `source_name`: `web`
- `website`: root website URL derived from `website_url`
- `evidence_url`: `source_url`
- `business_name`: leave blank if the API does not provide a real business name
- `address`: leave blank if not provided
- `description`: leave blank if not provided

Never invent business names, addresses, or descriptions.

Use `JobContact.objects.get_or_create()` and respect the existing unique constraint on `(search_job, normalized_number)`.

Use a short database transaction for each contact or small group of contacts. Do not keep a database transaction open while waiting for SSE events.

## 6. Reliable SSE connection

Implement a proper SSE parser.

Requirements:

- Read the stream line by line.
- Support `event:`, `id:`, and `data:` fields.
- Support multi-line `data:` fields.
- Ignore SSE comment/heartbeat lines beginning with `:`.
- Parse JSON event data safely.
- Use `Accept: text/event-stream`.
- Disable any client-side response buffering.
- Use a read timeout longer than the server's 15-second heartbeat interval.
- Keep the connection open until the remote job reaches a terminal state.
- Handle network disconnects and reconnect using the last received event ID through the `Last-Event-ID` header.
- Implement bounded reconnects using `BUSINESS_DISCOVERY_MAX_RECONNECTS`.
- Avoid duplicate contact insertion when an event is replayed.
- Handle malformed events without crashing the entire local search job.
- Handle HTTP 401/403 as authentication/configuration errors.
- Handle HTTP 429, 5xx, and connection failures with meaningful sanitized error reporting.
- Never log the API key or Authorization header.

The API persists ordered events, so reconnection using `Last-Event-ID` should allow the client to resume without losing already-published results.

## 7. Final reconciliation

When the SSE stream reaches a terminal state:

- Fetch the final result using `result_url`.
- Reconcile final results with the contacts already persisted from SSE.
- Use the existing unique-phone constraint so this step does not create duplicates.
- Ensure no result is lost if the connection was interrupted.
- Record the remote job ID, event count, reconnect count, successful website count, and relevant sanitized diagnostics in `SourceExecution.diagnostics` or `checkpoint`.
- Update `SourceExecution.result_count`, `request_count`, `error_count`, status, and completion time consistently.

If the remote job completes but returns fewer contacts than requested, preserve the contacts and report the shortfall accurately.

If remote integration fails, mark only the `web` source execution as failed or partial. Do not interrupt the other three search lanes.

Do not silently fall back to local SearXNG/Firecrawl after a remote failure. Local fallback should be controlled by the explicit configuration setting.

## 8. User interface

The existing `job_detail.html` page refreshes periodically and already displays results from `JobContact`.

Preserve this behavior or improve it safely.

The important requirement is that each contact must be persisted immediately when its SSE event arrives, so the user can see new results while the other sources and remote websites are still processing.

Do not wait for the final result before displaying contacts.

Keep existing filters, pagination, Excel export, JSON export, cancellation, and job status behavior working.

If useful, update the web source label to make it clear that it uses the remote Business Discovery service.

## 9. Testing

Add offline unit tests using mocked HTTP responses and mocked SSE streams. Tests must not call the real remote server or require a valid API key.

Cover at least:

1. Correct `POST /v1/discover` URL, Bearer authentication, and JSON payload.
2. City, province, and nationwide scope mapping.
3. Successful parsing of `website_completed` SSE events.
4. Immediate persistence of contacts before the stream completes.
5. Multiple phone numbers returned by one website.
6. Deduplication across different website events.
7. Enforcement of the local requested phone count.
8. Events with no result.
9. Heartbeat/comment handling.
10. `Last-Event-ID` reconnect behavior.
11. Final-result reconciliation without duplicates.
12. HTTP 401/403 and connection failures.
13. Remote failure isolation from the three MCP lanes.
14. Existing behavior when remote integration is disabled.

Run:

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test leads
```

Do not create migrations unless the existing schema genuinely requires them.

## 10. Constraints and delivery

- Preserve existing application behavior outside the remote web provider integration.
- Do not refactor unrelated MCP code.
- Do not change source budgets, MCP concurrency, search expansion, or phone normalization behavior without a concrete integration requirement.
- Avoid unnecessary new dependencies.
- Do not expose credentials in logs, test fixtures, screenshots, documentation, or Git commits.
- Update `.env.example` with empty placeholders only.
- Update relevant documentation with the new configuration and API behavior.
- Make sure both the Django process and Celery worker read the same environment settings in deployment.
- Test the integration thoroughly before declaring it complete.

At the end, provide:
1. A concise list of files changed.
2. A description of the integration flow.
3. Test commands and actual test results.
4. Any remaining limitations or deployment steps.

Do not claim that the integration works unless the tests demonstrate it.