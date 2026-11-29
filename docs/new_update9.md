# Task: Update Info Extractor to Fully Integrate with the New Business Discovery API

You are working inside the repository:

`https://github.com/ARVIN-B/info_extractor`

Your task is to update this repository so its Business Discovery integration is fully compatible with the latest implementation of:

`https://github.com/ARVIN-B/business-discovery`

**Important: Implement the changes directly. Do not stop after analyzing the code or writing a plan.**

## 1. Inspect both repositories before changing anything

First inspect the actual current code in both repositories, especially:

### Info Extractor
- `leads/business_discovery.py`
- `leads/test_business_discovery.py`
- `leads/web_search.py`
- `leads/tasks.py`
- `leads/views.py`
- `leads/models.py`
- `leads/aggregation.py`
- `config/settings.py`
- `docs/BUSINESS_DISCOVERY.md`
- `README.md`
- Existing migrations and checkpoint/recovery logic.

### Business Discovery
- `doc/INFO_EXTRACTOR_INTEGRATION.md`
- `README.md`
- `app/main.py`
- `app/job_manager.py`
- `app/job_store.py`
- `app/memory_guard.py`
- `tests/test_auto_jobs.py`

Use the current `main` branch implementation as the source of truth, not old documentation or assumptions from previous versions.

The latest Business Discovery implementation uses automatic job execution, durable SQLite checkpoints, sequential crawling, immediate result events, graceful cancellation, and memory-aware pause/resume.

Do not modify the Business Discovery repository. Only update Info Extractor.

## 2. Critical API compatibility fix

The current Business Discovery API returns:

`schema_version: 3`

This is the external API schema version. Internally, the new Business Discovery job storage model uses `job_model_version: 5`. Do not confuse these two versions.

The current Info Extractor client rejects schema version 3 because `_create_remote_job()` only accepts `None`, `2`, and `4`.

Fix this incompatibility.

The current API contract is:

### Create job

`POST /v1/discover`

Headers:

- `Authorization: Bearer <API_KEY>`
- `Content-Type: application/json`
- `Idempotency-Key: <stable key for this local SearchJob>`

Body:

```json
{
  "keyword": "موبایل",
  "province": "اصفهان",
  "count": null
}
```

Important:
- Keep `count` equal to `null`.
- Info Extractor owns the global unique-phone target across all sources.
- Business Discovery must not receive the Info target as a URL count, crawl limit, or job completion limit.
- Preserve the deterministic idempotency key based on the local SearchJob ID. Recreating a remote job after a worker interruption must resolve to the same remote job rather than creating a duplicate.

The response contains:

- `schema_version`
- `job_id`
- `events_url`
- `status_url`
- `result_url`
- `stop_url`

Continue validating that all returned URLs belong to the configured Business Discovery origin. Never trust arbitrary URLs returned by the remote service.

## 3. Replace the per-URL approval flow with automatic execution

This is one of the most important changes.

The new Business Discovery service automatically proceeds through its workflow:

1. Collects up to 100 candidate URLs.
2. Persists the search page and cursor checkpoints.
3. Starts sequential crawling.
4. Emits each newly extracted unique number immediately.
5. Emits `url_completed` when the candidate URL finishes.
6. Automatically proceeds to the next URL.
7. Searches for the next batch after completing the current batch.
8. Continues until search exhaustion or an explicit stop request.

There is no longer a requirement to approve every URL.

The current Info implementation still creates and sends pending Boolean decisions after `url_completed`. Remove this behavior from the current API v3 integration.

For API schema version 3:

- Never send `true` after `url_completed`.
- Never send `false` to stop normal execution.
- Never wait for a decision response before reading the next SSE event.
- Do not require `decision_id` or `decision_url`.
- Do not let missing legacy decision fields cause an otherwise valid event to fail.

The remote service retains a deprecated Boolean endpoint for old clients, but the new Info implementation must use the dedicated stop endpoint.

If you decide to retain support for older API schemas, isolate that logic explicitly behind a version-specific compatibility path. The current API v3 path must never use the old approval protocol.

## 4. Process `number_found` events immediately

The new API emits an SSE event named:

`number_found`

Its data structure is:

```json
{
  "result": {
    "number": "09123456789",
    "source_url": "https://example.ir/contact",
    "website_url": "https://example.ir/",
    "page_title": "Example Business",
    "page_description": "Business description"
  },
  "candidate_url": "https://example.ir/contact",
  "batch_number": 1,
  "successful_results": 1
}
```

Implement proper handling for this event.

Requirements:

- Read the actual result from `data.result`.
- Validate and normalize the mobile number using the existing Iranian mobile normalization utilities.
- Preserve `source_url` and `website_url`.
- Map `page_title` and `page_description` to the corresponding existing Info contact fields.
- Persist the number immediately using the existing shared contact aggregation mechanism.
- Use `persist_job_contact()` or the appropriate existing abstraction.
- Preserve the per-job transaction/locking behavior and the exact requested-phone limit.
- Update relevant statistics and diagnostics.
- Check whether the global target has been reached after successfully processing the event.
- If the target has been reached, request remote cancellation through the stop endpoint.

Do not create a parallel contact persistence mechanism or bypass the existing shared aggregation logic.

The `JobContact` table remains the authoritative source for the global unique-number count.

## 5. Handle `url_completed` correctly

The new `url_completed` event still contains aggregate results for compatibility:

```json
{
  "candidate_url": "https://example.ir/contact",
  "results": [
    {
      "number": "09123456789",
      "source_url": "https://example.ir/contact",
      "website_url": "https://example.ir/",
      "page_title": "Example Business",
      "page_description": ""
    }
  ],
  "new_results_count": 1,
  "error": null,
  "decision_id": "legacy-id",
  "decision_url": "/v1/jobs/JOB_ID/decisions/legacy-id",
  "batch_number": 1
}
```

For API v3:

- Do not send an approval request.
- Do not require the legacy decision fields.
- Preserve support for empty-result URLs and crawl errors.
- Process aggregate results idempotently when needed for compatibility or reconciliation.
- Avoid double-counting records already consumed through `number_found`.
- Ensure replaying an event cannot create duplicate contacts or inflate meaningful unique-result metrics.

The `number_found` event is the primary immediate delivery mechanism. The aggregate results in `url_completed` and the final result endpoint are useful for compatibility and reconciliation.

## 6. Stop behavior and global target

Info Extractor runs several sources concurrently:

- Neshan
- Balad
- Emalls
- Web / Business Discovery

All valid unique mobile numbers contribute to one shared target.

Preserve this architecture exactly.

The global target must continue to be enforced by the existing database-backed aggregation logic, not independently by each source.

The remote Business Discovery service should continue searching independently because it receives `count: null`.

When either condition occurs:

1. The Info SearchJob reaches its requested number of unique phones across all sources.
2. The user explicitly cancels the local SearchJob.

Send:

`POST /v1/jobs/{job_id}/stop`

Headers:

`Authorization: Bearer <API_KEY>`

No Boolean decision body is needed.

Preserve the graceful cancellation behavior:
- Do not terminate the Celery task abruptly.
- Allow already-running requests to finish where necessary.
- Preserve contacts already persisted.
- Let the remote service stop at its supported checkpoint boundaries.
- Reconcile final remote results where appropriate.
- Never persist contacts beyond the requested global target.

The existing stop-monitor thread and local cancellation checks should be reviewed and adapted rather than replaced unnecessarily.

## 7. SSE processing, checkpoints, and recovery

This integration must remain reliable if either the Info Celery worker or the Business Discovery service restarts.

Business Discovery uses durable events with monotonically increasing event IDs.

Reconnect with:

`Last-Event-ID: <last successfully processed event ID>`

Preserve the remote job ID and event cursor in:

`SourceExecution.checkpoint["business_discovery"]`

Requirements:

- Save the remote job ID before consuming the event stream.
- Preserve the stable Idempotency-Key.
- Process and persist an event before advancing its Last-Event-ID checkpoint.
- If a number cannot be persisted because of a recoverable database error, do not silently mark the event as successfully consumed.
- Replay must be safe.
- Repeated `number_found` events must not create duplicate contacts.
- Repeated `url_completed` events must not create duplicate contacts.
- Final-result reconciliation must also be idempotent.
- Preserve the existing reconnect limit and retry behavior.
- Do not lose previously collected contacts when a remote job fails or the event stream disconnects.
- Continue checking remote job status after an unexpected SSE EOF.
- Fetch the authoritative final result only after the remote job reaches a terminal state.

### Existing checkpoints containing pending decisions

The previous Info implementation may already have stored a `pending_decision` inside a remote checkpoint.

Handle these old checkpoints safely.

For an existing pending decision:

- If its value was `true`, the old worker had already persisted the corresponding `url_completed` results and intended to continue. Do not send a new decision request. Safely clear the obsolete pending state and advance the cursor only after preserving the already processed results.
- If its value was `false`, the old worker intended to stop. Translate that intent to the new dedicated stop endpoint before committing the corresponding event cursor.
- If the stop request fails, preserve enough checkpoint information to retry it.
- Do not discard the remote job ID or prior progress.

This migration must work without requiring a new database migration unless the existing checkpoint format truly cannot support it.

## 8. Memory-pressure pause/resume compatibility

The current Business Discovery implementation has a soft MemoryGuard.

It monitors Linux host available memory and cgroup memory usage. When memory pressure is detected, the remote job pauses between supported search/crawl checkpoints and resumes when pressure falls.

Important details:

- A memory pause is not a terminal job status.
- The remote job remains resumable.
- `current_stage` / `current_phase` may show `paused_memory`.
- The top-level job status remains non-terminal.
- The remote SSE endpoint sends heartbeat comments periodically, including while waiting.

Info must not mark the web lane as failed, completed, or cancelled merely because the remote job is memory-paused.

Review the configured SSE read timeout. The current remote service sends heartbeats approximately every 15 seconds, so the timeout must remain comfortably above that interval.

Do not implement a second memory-management mechanism in Info. Business Discovery owns its own memory-pressure pause/resume logic.

## 9. Final result reconciliation

When the remote job reaches one of these terminal events:

- `job_completed`
- `job_failed`
- `job_stopped`

Fetch:

`GET /v1/jobs/{job_id}/result`

The current API returns a result object with a top-level `results` array.

Each result contains:

- `number`
- `source_url`
- `website_url`
- `page_title`
- `page_description`

Update `_records_from_result()` and related helpers to accurately reflect the current API contract.

Continue reconciling final results even when the remote job reports failure, so already completed and persisted remote work is not lost.

Preserve correct local source status mapping:

- Completed remote job → completed, unless local processing errors require partial.
- Remote stopped because the global target was reached → stopped.
- Remote stopped because the local user cancelled → cancelled.
- Remote failed or remained incomplete → failed/partial according to existing local contacts and error rules.

Do not classify a normal search exhaustion as a remote failure.

## 10. Diagnostics and observability

Review `_REMOTE_DIAGNOSTIC_FIELDS` and `_remote_diagnostics()`.

The new API exposes useful operational metadata, including:

- `current_stage`
- `current_phase`
- `batch_number`
- `batch_size`
- `batch_url_count`
- `batch_processed_count`
- `batch_failed_count`
- `queued_url_count`
- `discovered_page_count`
- `processed_page_count`
- `successful_page_count`
- `successful_results`
- `total_unique_mobile_numbers`
- `current_query`
- `current_query_index`
- `next_search_page`
- `retry_at`
- `search_exhausted`
- `memory_pause`
- `last_checkpoint_at`
- `reason`
- `search_diagnostics`
- `warnings`
- `errors`

Preserve useful bounded diagnostics in `SourceExecution.diagnostics`.

Do not store:
- API keys
- Authorization headers
- Raw phone-number collections in diagnostic summaries
- Entire remote result collections inside diagnostics
- Unbounded event payloads

Keep `SourceExecution.request_count` meaningful: it counts HTTP calls made by Info to the Business Discovery API, not the remote service's SearXNG or Firecrawl requests.

Update empty-search explanations and error summaries to use the current response fields.

## 11. Tests

The current `leads/test_business_discovery.py` tests the older approval-based protocol. Replace obsolete expectations and add tests for the new API behavior.

At minimum, test:

1. API creation with `schema_version: 3` is accepted.
2. The create request always sends `count: null`.
3. The Idempotency-Key is stable for the same local SearchJob.
4. A `number_found` event is parsed from `data.result`.
5. A new contact is persisted immediately after `number_found`, without waiting for `url_completed`.
6. Duplicate `number_found` events do not create duplicate contacts.
7. `url_completed` does not trigger a Boolean approval request for API v3.
8. `url_completed` works when there are no results.
9. `url_completed` works when crawling reports an error.
10. The remote stop endpoint is called when the global target is reached.
11. Explicit local cancellation calls the stop endpoint.
12. The global target is never exceeded when multiple sources are contributing contacts.
13. Final-result reconciliation preserves missing results without duplication.
14. SSE reconnection resumes from the last successfully processed event ID.
15. Replayed events do not duplicate contacts.
16. Existing checkpoints with a pending `true` decision are migrated safely.
17. Existing checkpoints with a pending `false` decision are converted to a stop request.
18. A remote `paused_memory` phase is not treated as terminal.
19. A normal `search_exhausted` completion is handled correctly.
20. Remote failure preserves previously collected contacts and diagnostics.

Use mocked HTTP clients and deterministic event streams. Tests must not require live SearXNG, Firecrawl, or a deployed Business Discovery service.

Keep useful tests for backward compatibility only when the relevant legacy behavior is intentionally supported. Do not preserve obsolete approval tests just to keep them passing.

## 12. Documentation

Update:

`docs/BUSINESS_DISCOVERY.md`

It currently documents the old v4 approval workflow. Rewrite the relevant sections to accurately document the current API v3 automatic workflow.

Document:

- API schema version 3.
- Automatic URL progression.
- Immediate `number_found` handling.
- `url_completed` as a completion/aggregate event, not an approval request.
- The stop endpoint.
- Shared global target ownership in Info.
- SSE reconnection and Last-Event-ID.
- Durable checkpoints and remote-job recovery.
- Memory-pressure pause behavior.
- Final-result reconciliation.
- Current configuration variables.

Review the README and other integration documentation for stale references to per-URL Boolean approval.

Do not modify unrelated documentation or rewrite the entire project README unnecessarily.

## 13. Scope and compatibility constraints

Do not modify or regress:

- Neshan integration.
- Balad integration.
- Emalls integration.
- Existing provider adapters.
- MCP rate-limit and cooldown logic.
- Source scheduling and Celery recovery.
- Global unique-phone target enforcement.
- Existing contact aggregation and deduplication.
- SearchJob and SourceExecution status behavior.
- User cancellation behavior.
- Existing UI pages and output format, unless a change is genuinely required.

Do not alter production `.env` secrets or invent new credentials.

Do not change the Business Discovery service's search strategy or Firecrawl implementation from this repository.

Avoid new database migrations unless demonstrably necessary. Prefer adapting the existing `SourceExecution.checkpoint` JSON structure.

Keep changes focused on the integration contract and its tests.

## 14. Validation

After implementation, run:

```bash
python manage.py test leads
python manage.py check
python manage.py makemigrations --check --dry-run
```

Also run any relevant existing test suites that cover task recovery, contact aggregation, cancellation, and source execution.

Fix regressions rather than weakening or deleting useful tests.

Do not claim that live SearXNG or Firecrawl integration was tested unless you actually ran such a test.

## 15. Completion report

When finished, report:

1. What changed in the Business Discovery integration.
2. How API v3 and `number_found` are handled.
3. How stop and global target behavior work.
4. How old pending-decision checkpoints are handled.
5. How reconnect and recovery work.
6. Files changed.
7. Whether database migrations were needed.
8. Exact validation commands executed and their results.
9. Any remaining compatibility limitations.

Implement the changes directly in `info_extractor`. Do not stop after producing an analysis or implementation plan.