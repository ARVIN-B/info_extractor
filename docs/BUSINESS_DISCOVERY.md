# Remote Business Discovery web lane

When `BUSINESS_DISCOVERY_ENABLED=True`, the existing `web` source execution uses the remote Business Discovery API. It replaces SearXNG/Firecrawl for that execution; it does not add a fifth lane. Set the flag to `False` to use the existing local SearXNG and Firecrawl implementation. A remote error never silently switches providers.

## Configuration

Set these variables for both the Django web process and every Celery worker:

```dotenv
BUSINESS_DISCOVERY_ENABLED=True
BUSINESS_DISCOVERY_BASE_URL=http://195.248.240.152:8091
BUSINESS_DISCOVERY_API_KEY=your-private-token
BUSINESS_DISCOVERY_CONNECT_TIMEOUT=10
BUSINESS_DISCOVERY_READ_TIMEOUT=45
BUSINESS_DISCOVERY_MAX_RECONNECTS=5
```

The API key belongs in the ignored local `.env` or the deployment platform's secret environment settings. It is never included in application logs, diagnostics, test fixtures, or `.env.example`. The configured endpoint uses plain HTTP; a bearer token sent over public HTTP can be intercepted. For production, put the API behind HTTPS or a private authenticated tunnel, update `BUSINESS_DISCOVERY_BASE_URL`, and rotate any token that has already crossed an untrusted network.

## Search and result semantics

The create request sends `job.trade_name` as `keyword`, the selected city/province as `province` (or `ایران` for nationwide searches), and the requested phone count clamped to 1–100 as `count`. The remote `count` means websites to process, while the local requested count means unique mobile numbers. The local phone cap is enforced independently. Once that cap is reached, the client continues reading remote events through the terminal event so the remote work is drained; only a user cancellation stops local consumption.

The returned event, status, and result URLs are resolved relative to the configured base and required to remain on that same origin. The SSE stream is read incrementally with `Accept: text/event-stream`, ignores heartbeat comments, handles multi-line `data:`, and resumes using `Last-Event-ID` for a bounded number of reconnects. No database transaction is held while waiting for the stream. Each valid phone is normalized by the existing Iranian mobile utility and persisted immediately through `JobContact`; the existing per-job unique-phone constraint handles replay and cross-site duplicates. Names, addresses, descriptions, and URLs are saved only when the remote result actually supplies them.

After a terminal event/status, the client fetches the final result and reconciles it with already-saved SSE contacts. `SourceExecution.checkpoint` keeps the remote job and resume position so a restarted worker can continue the same remote job instead of creating another one. Sanitized `SourceExecution.diagnostics.business_discovery` records the remote job ID, event/reconnect counts, successful website count, malformed event count, and phone/contact counts. `result_count` represents successful remote websites; the job's visible progress and requested target remain based on unique local phone numbers.

## Deployment and validation

The project `.env.example` contains empty placeholders only. On Chabokan, configure the same variables in the web and Celery worker environments, restart both processes, then start a normal search. The job detail page already refreshes while running and reads `JobContact`, so each persisted SSE result appears before the remote job completes.

Offline regression tests use mocked HTTP/SSE responses and never call the public API:

```bash
python manage.py test leads.test_business_discovery
python manage.py check
python manage.py makemigrations --check --dry-run
```

No schema migration or new Python dependency is required.
