# New Update 7 Implementation Plan

## Assessment
- [x] Read the complete update specification and inspect current Django orchestration, source adapters, persistence, progress UI, Business Discovery client, and tests.
- [x] Confirm existing design uses one Celery job with four concurrent lane threads and durable per-source checkpoints.
- [x] Identify current mismatches: Business Discovery still assumes the old website event shape; MCP persistence and pagination use application quotas; global target checks can truncate in-flight batches; cancellation terminates running workers before remote graceful stop.

## Implementation
- [x] Migrate Business Discovery adapter to API v2: nullable count, idempotent creation, `url_results_found` flat records, durable SSE cursor, terminal state/result validation, and idempotent graceful stop.
- [x] Centralize concurrency-safe mobile deduplication and preserve complete in-flight provider batches after target crossing.
- [x] Remove arbitrary application page/call/result quotas while retaining provider schema limits, genuine API/provider constraints, retry bounds, and existing query checkpoints.
- [x] Ensure all four lanes begin concurrently, stop launching work after global target/cancellation, and keep source-local failures/limits isolated.
- [x] Make manual cancellation graceful and propagate it to Business Discovery without killing active URL/MCP work.
- [x] Align source lifecycle diagnostics and progress presentation with exhausted/limited/failed/stopped/target-reached outcomes, preserving legacy records.
- [x] Update configuration examples and project documentation; add safe migration only if model changes prove necessary.

## Validation
- [x] Add offline tests for API v2 schema/events/reconnect/stop, full batch persistence, target overshoot, cancellation, and four-source concurrent submission; retain the existing source-specific regression suite.
- [x] Run focused tests, full Django suite, `manage.py check`, migration drift check, and compile check using only this repository's `.venv`.
- [x] Review final diff for secret exposure, unintended data/schema changes, stale API assumptions, and unfinished checklist items.

## Completion evidence
- Offline API v2 contract, multi-result URL batch, global-target stop, SSE resume, old-event rejection, graceful user cancellation, and four-worker submission tests pass. The concurrency test verifies dispatch to four workers; it does not simulate live provider overlap.
- Full Django suite: 41 tests passed. `manage.py check`, `makemigrations --check --dry-run`, Python compileall, and `git diff --check` passed.
- Added migrations 0018 (source stopped state), 0019 (integer request counter), and 0020 (search-job heartbeat); no existing rows are deleted or reset.
- No live discovery request was sent. Provider behavior beyond the checked-in API contract remains deployment-dependent.
