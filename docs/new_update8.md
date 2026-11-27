# Task: Fully integrate Info Extractor with Business Discovery v4 and implement persistent MCP discovery until the requested unique mobile target is reached

You are currently working inside the `ARVIN-B/info_extractor` repository.

**Modify this repository only.** Business Discovery is a separate running API service. Treat it as an external dependency and use its current API contract below. Do not modify, deploy, reset, or overwrite the Business Discovery project.

The goal is to make Info Extractor reliably collect the exact number of unique, valid Iranian mobile numbers requested by the user, using all selected sources concurrently.

Do not merely write a plan or report findings. Inspect the current code, implement the changes, add regression tests, run the tests, and update the relevant documentation.

## 1. Understand the existing architecture first

Inspect the current workspace and understand at least these files and their relationships:

- `leads/business_discovery.py`
- `leads/mcp_client.py`
- `leads/sources.py`
- `leads/tasks.py`
- `leads/models.py`
- `leads/adapters.py`
- `leads/views.py`
- `config/settings.py`
- `leads/test_business_discovery.py`
- `leads/tests.py`
- Existing migrations and documentation.

The current architecture has four concurrent discovery lanes:

1. Neshan MCP
2. Balad MCP
3. Emalls MCP
4. Web discovery through Business Discovery

Preserve this architecture and the existing source-specific extraction logic. Do not replace it with a simplistic implementation or remove working source integrations.

The current workspace is the source of truth. Preserve existing changes and uncommitted work. Do not run `git reset`, `git checkout`, or `git pull`.

## 2. Critical: Integrate the new Business Discovery v4 approval protocol

The remote service is available through the existing settings:

- `BUSINESS_DISCOVERY_ENABLED`
- `BUSINESS_DISCOVERY_BASE_URL`
- `BUSINESS_DISCOVERY_API_KEY`

Keep authentication through the Bearer token. Never hardcode credentials or expose API keys in logs, checkpoints, diagnostics, or user-facing messages.

The remote API contract is:

### Create a remote job

`POST /v1/discover`

Request body:

```json
{
  "keyword": "business category",
  "province": "city or province",
  "count": null
}
```

Important: keep `count: null`. The remote service must search independently of the local target. Info Extractor owns the global unique-mobile target because results can come from MCP and web simultaneously.

The API returns `job_id`, `status_url`, `events_url`, `result_url`, and `stop_url`.

Keep the idempotency key derived from the local SearchJob ID. A worker restart must not create a duplicate remote job.

### Consume the remote SSE stream

The remote service uses durable SSE events and supports `Last-Event-ID`.

Relevant events include:

- `job_started`
- `page_started`
- `url_results_found`
- `url_completed`
- `page_completed`
- `decision_received`
- `warning`
- `search_exhausted`
- `job_completed`
- `job_failed`
- `job_stopped`

The critical event is `url_completed`.

The new Business Discovery implementation processes URLs sequentially. After every URL, it enters `awaiting_approval` and waits for Info Extractor to send a decision. This happens even when:

- No mobile number was found.
- The URL produced no usable information.
- Firecrawl failed for that URL.
- The URL completed with an error.

**Info Extractor MUST handle every `url_completed` event and send a decision.**

The event data includes:

- `candidate_url`
- `results`
- `new_results_count`
- `error`
- `decision_id`
- `decision_url`
- `batch_number`

Use the returned `decision_url`, validate that it belongs to the configured Business Discovery origin, and POST a raw JSON Boolean:

`POST {decision_url}`

Body must be exactly:

```json
true
```

or:

```json
false
```

Do not send an object such as `{"continue": true}`. Do not send a string such as `"true"`.

### Decision logic

At the moment each `url_completed` event is processed:

- If the global number of unique valid mobile contacts is below `job.requested_phone_count`, send `true`.
- If the requested target has been reached, send `false`.
- If the local job has been cancelled, send `false` or use the appropriate graceful stop operation.

This decision is automatic. Do not ask the user to approve every URL manually.

**Never forget to send a decision for a completed URL, including URLs that returned zero numbers or an error.** Otherwise, the remote job will remain blocked at `awaiting_approval`.

The service first collects a batch of URLs, then crawls them one at a time and waits for approval after each URL. Once its current batch is consumed, it can search for another batch. Preserve this behavior.

### SSE reliability and recovery

Preserve and improve:

- `Last-Event-ID` reconnection.
- Persistent remote job ID.
- Checkpointed event progress.
- Idempotent decision submission.
- Final result reconciliation.
- Graceful stop behavior.

A particularly important failure scenario:

The decision POST may succeed remotely, but the HTTP response may be lost. In that case, retrying the same `decision_id` with the same Boolean must be safe.

Persist the pending decision ID and its intended Boolean before attempting delivery. Retry the same decision, never a different decision for an already-used ID.

Do not lose a pending approval after a worker restart or SSE reconnection.

Do not advance the saved event cursor in a way that permanently loses an unprocessed `url_completed` decision.

When the global target is reached by an MCP lane while the web lane is waiting, the existing global-stop monitor must still gracefully stop the remote job. Continue consuming SSE until the remote job reaches a terminal state, then retrieve its final result.

Keep the existing remote final-result reconciliation and deduplication.

## 3. Critical: MCP sources must continue until the requested target is reached

This is equally important.

Currently, MCP calls have limited retry behavior, and `RATE_LIMITED` / `LONG_COOLDOWN` executions can become terminal. The task runner may then finish the entire job with fewer contacts than requested.

Change this behavior.

**A temporary provider limit must pause only that provider. It must not terminate its discovery lane or cause the entire SearchJob to become partial while retry is possible.**

Neshan, Balad, and Emalls must each continue independently until:

1. The global requested unique-mobile target is reached.
2. That provider has genuinely exhausted its available search results.
3. The user cancels the job.
4. A permanent, non-recoverable provider error occurs.

### Rate-limit handling

Detect and distinguish:

- HTTP 429.
- Too many requests.
- Provider rate limits.
- Daily quota exhaustion.
- Monthly quota exhaustion.
- `Retry-After` headers.
- Rate-limit reset timestamps.
- Provider-specific cooldown messages.

When a source hits a temporary limit:

1. Preserve every result already received.
2. Save its exact pagination cursor and checkpoint.
3. Record the cooldown using the existing `SourceRateLimit` model.
4. Set `cooldown_until` accurately.
5. Pause that source only.
6. Let the other source lanes continue running.
7. Wait until the provider is expected to accept requests again.
8. Resume the same source from the exact incomplete operation.
9. Continue searching.

**Do not consider a source exhausted merely because it returned HTTP 429.**

Do not use the current finite inline retry count as the maximum number of rate-limit recovery attempts. A source must be able to encounter multiple rate limits, wait each time, and resume until the target is achieved or that source is genuinely exhausted.

Use the provider's actual `Retry-After` or reset timestamp whenever available.

For daily/monthly quotas, use the configured daily/monthly cooldown values or an authoritative provider reset time.

Use capped exponential backoff with jitter when the provider gives no usable delay. Avoid busy loops and repeated requests during an active cooldown.

Do not bypass a provider's rate limits, authentication, account quotas, or access restrictions.

### Exact checkpoint recovery is mandatory

Check the current pagination and detail-extraction checkpoints carefully.

A particularly important case is when:

- A search page succeeds.
- Several records have already been processed.
- A detail request for one record hits HTTP 429.

After the cooldown, the application must retry that exact incomplete detail operation. It must not skip the record merely because its search page was already consumed.

Likewise, do not restart all pagination from page one unnecessarily or lose previously collected results.

Persist enough information to resume:

- Query variant.
- Area/city.
- Page number or provider cursor.
- Record offset.
- Source record ID.
- Pending operation type, when required.
- Cooldown time.

The recovery must be safe against duplicate records and duplicate mobile numbers.

### Internal budgets and pagination

Audit all current application-level limits, including:

- `SOURCE_RATE_LIMIT_MAX_RETRIES`
- `SOURCE_RATE_LIMIT_MAX_INLINE_WAIT_SECONDS`
- `SOURCE_RATE_LIMIT_COOLDOWN_SECONDS`
- Daily/monthly cooldown configuration.
- `MCPBudgetExhausted`
- Any global or per-source MCP call budgets.
- Maximum pages per source.
- Pagination batch limits.
- Query variant limits.
- Any old fair-share or reserved-budget logic.

Remove arbitrary application-level total-call/page quotas when they prevent a source from continuing toward the user's target.

Do not confuse a checkpoint batch size with a total pagination limit.

For paginated providers:

- Follow their declared page range or next-page cursor.
- For genuinely unbounded pagination, continue until the provider indicates the end.
- Test that pagination works beyond legacy page limits such as 50 pages.
- Do not stop after one or two pages merely because an internal batch finished.

Keep provider-declared hard limits and safety constraints. Do not invent endless pages when a provider has actually exhausted its results.

Detect repeated identical pages or non-advancing cursors to prevent an infinite duplicate loop. Report the condition accurately.

### Permanent errors are different

Do not retry forever on errors that cannot be fixed by waiting, such as:

- Invalid API key (401/403).
- Missing MCP executable.
- Invalid tool schema.
- Unsupported tool arguments.
- Permanently unavailable provider endpoint.
- Invalid location or unrecoverable configuration.

Mark these sources failed/partial with a clear diagnostic, preserve collected data, and allow other lanes to continue.

The unlimited continuation requirement applies to recoverable rate limits and temporary provider availability, not permanent configuration errors.

## 4. Global target must be exact and shared across all lanes

The user's requested number is the number of **unique valid Iranian mobile numbers in the current SearchJob**, not the number of businesses, pages, or raw phone values.

Use `JobContact` and its normalized unique `09XXXXXXXXX` number as the canonical target counter.

All four lanes contribute to the same global target.

For example, if the user requests 100 numbers:

- Neshan contributes 20 unique numbers.
- Balad contributes 15 new unique numbers.
- Emalls contributes 25 new unique numbers.
- Web contributes the remaining 40.

The job should stop discovery when the total reaches 100.

Do not require every source to independently produce 100 numbers.

Do not let one source's duplicate numbers inflate progress.

### Prevent overshooting

The final JobContact result set must contain exactly the requested number of unique mobile numbers when the target is reached.

Because multiple lanes run concurrently and an MCP page or web event may contain multiple records, checking the target only before starting a request is insufficient.

Enforce the target atomically when creating JobContact rows:

- Lock the SearchJob row in a transaction.
- Recount current unique JobContact rows.
- Do not insert another JobContact once the requested target has been reached.
- Respect the database unique constraint.
- Make this safe when multiple source threads attempt to insert simultaneously.

Do not truncate or corrupt source evidence to achieve this. Preserve useful business/evidence records where appropriate, but never let the final job contact list exceed the requested number.

Once the target is reached:

- Start no new provider requests.
- Stop further MCP discovery gracefully.
- Send `false` to a pending Business Discovery URL decision.
- Request remote stop if necessary.
- Preserve complete results already received.
- Finish the job as `COMPLETED`.

When the target cannot be reached because every selected source is genuinely exhausted or permanently unavailable, report the actual number versus the requested target and mark the result honestly as `PARTIAL` or `FAILED`, as appropriate.

Never report success below the requested target.

## 5. Task orchestration and long-running job reliability

Review `run_search_job` and its lane orchestration.

The current task uses four concurrent lanes and a heartbeat. Preserve parallel execution.

Refactor the orchestration so that `RATE_LIMITED` and `LONG_COOLDOWN` are waiting states, not terminal outcomes.

A lane in cooldown must resume after the cooldown expires. Other lanes must not wait for it.

The SearchJob must remain in a running/waiting state while at least one selected source is still recoverable or waiting for a known cooldown expiry.

Keep the heartbeat running during long searches and cooldowns.

If a cooldown is too long to justify holding a worker thread, implement a durable delayed continuation/rescheduling mechanism using the existing Celery architecture. It must preserve all source checkpoints and must not create duplicate active jobs or restart completed lanes.

Ensure stale-job recovery also handles paused/retryable source executions correctly.

Manual cancellation must stop all lanes and the remote Business Discovery job gracefully. Already-collected results must remain saved.

## 6. UI and status visibility

Keep the existing UI and user workflow.

The user still enters:

- Business category / keyword.
- City or geographic scope.
- Requested number of mobile numbers.

Make the job detail/status page accurately display:

- Requested unique mobile target.
- Current unique mobile count.
- Per-source progress.
- Per-source status.
- Rate-limit/cooldown status.
- Next retry time when known.
- Number of pages/records inspected.
- Number of valid unique numbers contributed.
- Source-specific errors and warnings.

A rate-limited source must be displayed as waiting/paused, not completed or failed.

Do not show the entire SearchJob as completed while the requested target is unmet and a source is still waiting for a recoverable cooldown.

Avoid unnecessary UI redesign.

## 7. Tests — mandatory

Add regression tests using mocks. Do not make real production discovery calls as part of the automated test suite.

### Business Discovery tests

Test all of the following:

1. New job creation uses `count: null`.
2. The adapter handles `url_completed`.
3. It sends raw JSON `true` when the global target is still unmet.
4. It sends raw JSON `false` when the target is reached.
5. It sends a decision even when a URL returns zero numbers.
6. It sends a decision even when the URL reports a Firecrawl error.
7. It uses the returned decision URL and validates its origin.
8. It handles decision retries safely and idempotently.
9. It does not lose pending decisions after worker restart.
10. It reconnects using `Last-Event-ID` without duplicating contacts.
11. It stops the remote job when an MCP lane reaches the global target.
12. It reconciles the authoritative final result without creating duplicate contacts.

### MCP tests

Test all of the following:

1. HTTP 429 with a short `Retry-After`.
2. HTTP 429 with a long `Retry-After`.
3. Daily quota cooldown.
4. Monthly quota cooldown.
5. Missing reset time and fallback cooldown.
6. A source pauses while the other three lanes continue.
7. A paused source resumes automatically after its cooldown.
8. A second rate limit after resumption causes another pause and another recovery.
9. A detail-request rate limit resumes the exact incomplete record.
10. A search-page rate limit resumes the exact page/cursor.
11. Pagination continues beyond 50 pages where the provider supports it.
12. Duplicate pages/cursors do not produce infinite loops.
13. One permanently failing source does not stop the other sources.
14. Worker recovery preserves all checkpoints and does not lose prior results.

### Global target tests

Test:

1. Unique phone numbers are counted across all four lanes.
2. Duplicate numbers from different sources count only once.
3. Concurrent source results cannot exceed the requested JobContact target.
4. Reaching the target stops starting new source requests.
5. A pending Business Discovery decision receives `false` when an MCP lane reaches the target.
6. A rate-limited lane does not cause premature `PARTIAL` status.
7. The job remains active while a recoverable source is waiting.
8. If every source is genuinely exhausted below target, the job reports the actual count and a truthful partial result.
9. Manual cancellation works and preserves already-collected results.

Run:

```bash
python manage.py test leads
python manage.py check
python manage.py makemigrations --check --dry-run
```

Use the project's virtual environment where applicable.

Fix regressions rather than weakening or deleting existing tests.

If new database fields are genuinely necessary, add proper Django migrations. Never delete existing data or reset production tables.

## 8. Documentation and final report

Update the relevant documentation, especially:

- `docs/BUSINESS_DISCOVERY.md`
- `docs/SEARCH_RELIABILITY_CHECKLIST.md`
- `docs/SOURCE_CATALOG.md`
- `README.md`

Document:

- Business Discovery v4 URL approval behavior.
- Automatic continuation decisions.
- Global unique-mobile target.
- MCP cooldown and automatic resumption.
- Exact checkpoint recovery.
- How permanent provider failures differ from temporary rate limits.

At the end, give me a concise implementation report containing:

1. Files changed.
2. How Business Discovery v4 approval is handled.
3. How MCP sources pause and resume after rate limits.
4. How the exact requested mobile target is enforced.
5. Database migrations added, if any.
6. Automated test results.
7. Any remaining limitations that genuinely cannot be fixed in this repository.

Do not claim that a live integration test passed unless you actually performed one.

**Final acceptance criterion:** A user can submit a category, city, and requested mobile count. All four sources work concurrently. Every temporary MCP rate limit pauses only that source and later resumes from its saved checkpoint. The web lane automatically approves each completed URL through Business Discovery v4. Discovery continues until exactly the requested number of unique valid Iranian mobile contacts has been collected, unless all sources are genuinely exhausted or the user cancels. A temporary rate limit must never silently turn a recoverable search into a completed or partial job.