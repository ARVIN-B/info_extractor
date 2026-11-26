# Remote Business Discovery integration plan

## Baseline review

- [x] Read `docs/final_update.md` and map its requirements to the current Django/Celery architecture.
- [x] Confirm the four existing lanes (`neshan`, `balad`, `emalls`, `web`), parallel orchestration, existing contact normalization, and `(search_job, normalized_number)` uniqueness.
- [x] Confirm the current web lane is SearXNG discovery plus Firecrawl crawling, and `SourceExecution.diagnostics` can hold sanitized integration metadata without a migration.
- [x] Record existing `SourceExecution` status/count conventions and UI refresh behavior before implementation.

## Implementation

- [x] Add environment-backed remote provider configuration and store the supplied key only in the ignored local `.env`; keep `.env.example` empty of secrets.
- [x] Implement authenticated job creation, same-origin URL resolution, incremental SSE parsing, and bounded `Last-Event-ID` reconnects.
- [x] Persist each valid unique mobile immediately, enforce the local phone cap, and continue consuming remote events to terminal state unless the local job is cancelled.
- [x] Fetch and reconcile final results, preserving remote IDs/counts/reconnects and sanitized diagnostics.
- [x] Route the existing `web` lane to remote discovery when enabled; retain SearXNG/Firecrawl only as the explicitly disabled fallback.
- [x] Keep source failures isolated to the web lane and retain existing user-visible progress, cancellation, filters, pagination, and exports.

## Verification and delivery

- [x] Add offline mocked tests for request payload/auth, scope mapping, SSE parsing/persistence, caps, dedupe, reconnect, reconciliation, failure isolation, and fallback.
- [x] Run `manage.py check`, `makemigrations --check --dry-run`, and `manage.py test leads` using the project `.venv`.
- [x] Update `.env.example` and operator documentation; do not expose credentials.
- [x] Run `git diff --check` and review changed files for secret leakage and unrelated changes.
