# Task: Integrate Business Discovery API v2 into info_extractor and implement fully concurrent multi-source discovery

You are working directly inside the existing `ARVIN-B/info_extractor` project. You have access to the complete codebase. Do not ask me to provide repository files or manually explain its architecture.

Your task is to inspect the existing implementation, understand its current behavior, and implement the integration and concurrency changes described below.

This is a production-oriented modification, not an MVP or a simplified rewrite.

## 1. Main objective

Integrate the latest version of the `business-discovery` API into the existing `info_extractor` application.

The existing discovery sources are:

1. Neshan MCP
2. Balad MCP
3. Emalls MCP
4. Web discovery through the Business Discovery API

All four sources must execute concurrently for the same discovery job.

Do not execute them sequentially.

Do not wait for one source to finish before starting another.

Do not introduce arbitrary per-source result limits, page limits, or request-count limits in the application orchestration layer.

Each source must independently continue discovering results until one of these conditions occurs:

- The global target has been reached.
- That source has exhausted its available search space or pagination.
- That source encounters an unrecoverable error or an actual provider-imposed limit.
- The user explicitly stops the overall job.

When a source reaches its own limit or finishes its search space, mark that source as completed and never send further requests to it for that job. Other sources must continue running.

## 2. Business Discovery API v2 integration

The latest API is:

`http://195.248.240.152:8091`

Read the current API contract from the existing Business Discovery implementation, its README, and the existing test client behavior. Do not rely on outdated API assumptions.

The current API uses schema version 2.

### Job creation

Use:

`POST /v1/discover`

Authentication:

`Authorization: Bearer <API_KEY>`

Request fields:

- `keyword`
- `province`
- `count`

Important: When integrating this API into the multi-source orchestrator, create the Business Discovery job with `count: null`.

Reason: The API must continue processing independently. The global target belongs to the info_extractor orchestrator, not to an individual source.

Do not convert null into a large arbitrary number.

### SSE integration

Consume:

`GET /v1/jobs/{job_id}/events`

Support durable SSE reconnection using `Last-Event-ID`.

The current API publishes complete URL result batches through:

`url_results_found`

Its payload contains:

`data.results`

Each item is a flat record with these fields:

- `number`
- `source_url`
- `website_url`
- `page_title`
- `page_description`

IMPORTANT:

Do not implement the old one-result-per-event `result_found` behavior.

One `url_results_found` event may contain multiple mobile numbers. Process every item in the batch.

Validate and normalize records before passing them to the central aggregator.

Preserve the exact `source_url`. Do not replace it with `website_url`.

`website_url` represents the root website, whereas `source_url` represents the actual page where the number was found.

### Graceful stop

When the global target is reached, call:

`POST /v1/jobs/{job_id}/stop`

Use the same Bearer authentication.

The API supports graceful stopping:

- No new candidate URLs should start.
- URLs already being processed are allowed to finish.
- All newly discovered numbers from those URLs must still be published.
- The final job state should become `stopped`.

Do not immediately kill the SSE connection when requesting stop.

Continue consuming SSE until a terminal event is received.

Handle:

- `job_completed`
- `job_failed`
- `job_stopped`

Also retrieve and validate the final job result when appropriate.

### Important concurrency behavior

The Business Discovery API has URL-atomic result publication.

This means the global target may be exceeded.

For example:

- Global target: 100
- Other sources have already found: 97
- Business Discovery publishes a completed URL containing 8 new numbers

The orchestrator must preserve all 8 valid unique results, even though the final total becomes 105.

Never truncate a completed URL's results to fit the target.

Never discard results from an already-started URL simply because the global target was reached while it was running.

## 3. Concurrent execution of all four sources

Refactor the discovery orchestration so all four sources start concurrently.

The intended architecture is:

- One central orchestrator per job.
- Four independent source workers/tasks.
- One central result aggregator.
- One shared global target.
- One shared job cancellation/stop signal.

Use the project's existing asynchronous architecture where possible. Do not introduce unnecessary frameworks or rewrite unrelated components.

Each source worker must have independent state:

- `running`
- `completed`
- `exhausted`
- `limited`
- `failed`
- `stopped`

Use appropriate states according to the existing application's conventions.

A source must not block another source.

A slow or temporarily unavailable MCP must not prevent the other sources from returning results.

A source that has completed or failed must not continue receiving requests.

### No arbitrary per-source caps

Remove application-level restrictions that artificially limit how many results each source can contribute.

For example, do not divide a target of 100 into four separate targets of 25.

Do not stop Neshan just because it has produced 25 results while Balad has produced fewer.

Do not impose an arbitrary maximum number of pages, calls, or records per source solely to distribute work evenly.

Instead:

- Request the maximum number of records that the provider/tool actually supports per request.
- Continue pagination or subsequent requests while more results are available.
- Respect real provider constraints, API response limits, rate limits, and pagination boundaries.
- Detect genuine exhaustion or provider-imposed limits.
- Mark that source completed and stop requesting it when it cannot provide more results.

Do not mistake an empty intermediate response, temporary network failure, or retryable error for permanent exhaustion.

Use bounded retries and appropriate backoff for transient errors. Avoid infinite retry loops.

If a provider explicitly reports rate limiting or quota exhaustion, handle it according to its actual response semantics and mark the source limited when appropriate.

## 4. Central aggregation and deduplication

All sources must send discovered records to one central aggregation layer.

Do not let each source independently decide whether the global target has been reached.

The aggregator must be concurrency-safe.

Normalize Iranian mobile numbers consistently before deduplication.

At the global level, a mobile number must only be counted once, even if multiple sources or URLs discover it.

Use atomic synchronization/transactions as appropriate to avoid race conditions.

The aggregator must:

1. Receive a source result.
2. Validate the mobile number.
3. Normalize the number.
4. Check global deduplication.
5. Persist new unique results.
6. Update global counters.
7. Publish the result to the application's existing live progress mechanism.
8. Check whether the global target has been reached.
9. Signal graceful stopping to all source workers when the target is reached.

Do not lose results when multiple sources return records simultaneously.

Do not publish duplicates.

Keep source attribution.

Each result should retain, where available:

- `number`
- `source`
- `source_url`
- `website_url`
- `page_title`
- `page_description`

For MCP sources, inspect their actual output schemas and map the relevant source URL and metadata accurately.

For Business Discovery, preserve its returned fields exactly.

Do not fabricate URLs, titles, descriptions, or source attribution.

If a field is unavailable, represent it using the existing application's established nullable/empty-field convention.

A record without a valid mobile number must not increase the global count.

## 5. Global target and graceful stopping

The target entered by the user is a global target shared by all four sources.

Example:

Global target = 100

During execution:

- Neshan discovers 30 unique numbers.
- Balad discovers 20 unique numbers.
- Emalls discovers 15 unique numbers.
- Business Discovery discovers 35 unique numbers.

Total = 100.

Once the target is reached:

- Set a shared stop signal.
- Stop initiating new MCP requests.
- Do not start new pagination operations.
- Request graceful stop from Business Discovery using its stop endpoint.
- Allow already-running requests and in-flight operations to finish safely.
- Collect valid new unique results from those operations.
- Preserve complete result batches.
- Do not truncate results to exactly 100.

The final result may exceed the requested target due to concurrent in-flight work and URL-atomic publication.

This is intentional.

If one source exhausts its search space, the other sources must continue.

If all four sources become completed, exhausted, limited, or failed before the target is reached, finish the overall job with an appropriate partial-results status and clear source-level explanations.

If the user manually stops the job, propagate the stop request to all sources, including the Business Discovery stop endpoint.

Stopping must be idempotent and must not cause duplicate stop requests or inconsistent states.

## 6. Source lifecycle and progress visibility

Extend the existing progress/status mechanism rather than creating an unrelated parallel system.

The application should expose the state of each source independently.

At minimum, track:

- Source name
- Current status
- Number of requests made
- Number of records received
- Number of new unique mobile numbers contributed
- Number of duplicates
- Current pagination/cursor information when available
- Last error
- Completion/limit reason

Also track global:

- Requested target
- Total unique mobile numbers
- Total records received
- Total duplicates
- Number of active sources
- Number of completed sources
- Overall job status

The frontend should be able to distinguish:

- A source is still running.
- A source has exhausted its search space.
- A source has hit an actual provider limit.
- A source has failed.
- The global target has been reached.
- The job has been manually stopped.

Do not report a source as completed merely because it has temporarily returned no results.

## 7. Persistence and reliability

Inspect the existing database models and job lifecycle before making changes.

Preserve existing data and compatibility.

Do not delete existing records or reset the database.

If schema changes are necessary:

- Create proper migrations.
- Preserve existing jobs.
- Provide safe defaults for existing records.
- Avoid destructive migrations.

Ensure that concurrent source workers cannot corrupt counters or produce duplicate persisted results.

Ensure that a process restart does not silently leave jobs permanently marked as running.

Follow existing recovery conventions and improve them where necessary.

Do not expose API keys in logs, API responses, frontend code, or error messages.

Keep the Business Discovery API key in server-side configuration/environment variables. Reuse existing configuration conventions where possible.

Do not hardcode secrets.

## 8. Preserve existing functionality

Before changing code, inspect:

- Existing Django models.
- Existing discovery services.
- Neshan MCP integration.
- Balad MCP integration.
- Emalls MCP integration.
- Existing SearXNG/Firecrawl web-search implementation.
- Celery/background job architecture, if present.
- Existing SSE/WebSocket/progress implementation.
- Frontend job creation and progress screens.
- Existing export functionality.
- Existing result filtering and deduplication.
- Existing configuration and deployment conventions.

Integrate Business Discovery as the web-discovery source for this workflow.

Avoid running a duplicate independent SearXNG/Firecrawl discovery pipeline for the same job if Business Discovery already performs that work.

However, do not remove or break existing SearXNG/Firecrawl functionality if other parts of the application depend on it.

Preserve existing user-facing behavior unless a change is necessary for the requested functionality.

## 9. Testing requirements

Add meaningful automated tests for the new architecture.

At minimum, test:

1. All four sources start concurrently.
2. A slow source does not block the other sources.
3. Each source continues independently.
4. A completed source receives no further requests.
5. A genuinely exhausted source is marked completed.
6. Temporary errors are retried appropriately.
7. Permanent source errors do not terminate unrelated sources.
8. Provider-imposed limits stop only the affected source.
9. Global target is calculated across all sources.
10. Duplicate numbers returned by different sources are counted once.
11. Concurrent results do not cause counter race conditions.
12. Reaching the global target stops all sources gracefully.
13. In-flight MCP requests can finish and their valid results are retained.
14. Business Discovery is created with `count: null`.
15. Business Discovery SSE correctly processes `url_results_found` with multiple records.
16. Business Discovery does not rely on the obsolete `result_found` event.
17. SSE reconnection using `Last-Event-ID` does not lose or duplicate results.
18. Business Discovery receives the graceful stop request when the global target is reached.
19. Results from active Business Discovery URLs are preserved after stop.
20. The overall job finishes correctly when all sources are exhausted before the target.
21. Manual job cancellation propagates to all four sources.
22. Existing functionality and old persisted jobs remain compatible.

Use mocks/fakes for MCP providers and Business Discovery HTTP/SSE responses.

Do not run real discovery searches as part of automated tests.

## 10. Implementation approach

Work in this order:

1. Inspect the complete existing architecture.
2. Identify all current per-source limits and sequential execution points.
3. Map the existing MCP output schemas and pagination mechanisms.
4. Read the latest Business Discovery API implementation/README contract.
5. Design the central orchestrator and shared aggregator.
6. Implement the API v2 adapter.
7. Implement concurrent source execution.
8. Implement source-specific exhaustion and limit handling.
9. Implement global target and graceful stopping.
10. Update persistence and progress reporting.
11. Update frontend only where required.
12. Add and run automated tests.
13. Check migrations and backward compatibility.
14. Update project documentation and configuration examples.

Do not stop after producing an implementation plan. Implement the changes.

Do not rewrite the whole project unnecessarily.

Do not silently remove existing functionality.

Do not use arbitrary hardcoded fallback limits to simulate unlimited discovery.

## 11. Final report

When finished, provide a concise but technically specific report containing:

- Files changed.
- Architecture implemented.
- How the four sources run concurrently.
- How each source detects exhaustion or provider limits.
- How global deduplication and target counting work.
- How Business Discovery v2 SSE and graceful stop are integrated.
- Database migrations created.
- Tests executed and their results.
- Any remaining issues or assumptions.
- Required environment variables and deployment steps.

Be honest about anything not implemented or not tested.

The final implementation must preserve the core requirement:

**All four discovery sources run concurrently, independently continue searching without arbitrary per-source quotas, and stop only when the global target is reached, that particular source is genuinely exhausted/limited, or the user manually stops the job.**