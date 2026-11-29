# New Update 8 Implementation Plan

> Historical implementation record. Business Discovery API v3 supersedes the v4 URL-decision workflow in this plan; the current contract is documented in [BUSINESS_DISCOVERY.md](BUSINESS_DISCOVERY.md).

## Assessment
- [x] Read the full update and inspect the current four-lane design, Business Discovery adapter, MCP retry/cooldown flow, persistence models, and recovery logic.
- [x] Verify the current Business Discovery v4 contract: `url_completed` always needs a durable, idempotent Boolean decision.
- [x] Identify correctness gaps: v4 URL decisions are not sent; MCP rate limits become terminal; rate-limited catalog details can be skipped on resume; and current contact persistence allows overshooting the target.

## Implementation
- [x] Add durable pending decision state and raw Boolean decision delivery for every `url_completed`, with origin validation, retry idempotency, and SSE cursor safety.
- [x] Reconcile URL results before deciding; send `true` below target, otherwise `false`, and honor local cancellation.
- [x] Enforce the exact JobContact target atomically across all four lanes while retaining business/evidence records and deduplication.
- [x] Make MCP rate limits waiting states with persisted cooldowns, repeated recovery, retry/reset parsing, and independent lane continuation.
- [x] Persist exact page/record/detail operation checkpoints and resume the incomplete operation after cooldown.
- [x] Keep SearchJob active while recoverable sources wait; preserve heartbeat, cancellation, and stale recovery.
- [x] Show source cooldown/retry/progress state in the existing UI.
- [x] Update the specified docs and add the `resume_after` migration.

## Validation
- [x] Add offline regression tests for v4 decisions, exact target enforcement, MCP cooldowns, and recovery.
- [x] Run `python manage.py test leads`, `check`, migration drift check, and compile check through `.venv`.
- [x] Audit final diff for credentials, destructive changes, and accurate completion claims; no live external source test was run.
