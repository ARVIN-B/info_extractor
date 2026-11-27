"""Client for the remote incremental Business Discovery API."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import timedelta
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlparse

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import JobContact, SearchJob, SourceExecution
from .aggregation import persist_job_contact
from .normalization import normalize_iranian_mobile, short_business_description
from .web_search import _public_http_url, _root_website

logger = logging.getLogger(__name__)
_TERMINAL_STATES = {"completed", "complete", "failed", "cancelled", "canceled", "stopped"}


class BusinessDiscoveryError(RuntimeError):
    def __init__(self, message, *, status_code=None, rate_limited=False):
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


@dataclass
class SSEEvent:
    event: str
    data: str
    event_id: str = ""


@dataclass
class LaneStats:
    request_count: int = 0
    event_count: int = 0
    reconnect_count: int = 0
    malformed_event_count: int = 0
    contact_error_count: int = 0
    warning_count: int = 0
    successful_websites: set[str] = field(default_factory=set)
    valid_numbers_seen: int = 0
    contacts_created: int = 0
    records_received: int = 0
    duplicates: int = 0
    stop_lock: object = field(default_factory=threading.Lock, repr=False)


def iter_sse_events(lines):
    """Parse SSE lines, including comments, persistent IDs, and multi-line data."""
    event_name = "message"
    data_lines = []
    last_event_id = ""
    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
        line = line.rstrip("\r\n")
        if not line:
            if data_lines:
                yield SSEEvent(event_name or "message", "\n".join(data_lines), last_event_id)
            event_name = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field_name, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            event_name = value or "message"
        elif field_name == "data":
            data_lines.append(value)
        elif field_name == "id" and "\x00" not in value:
            last_event_id = value
    if data_lines:
        yield SSEEvent(event_name or "message", "\n".join(data_lines), last_event_id)


def _base_url():
    value = settings.BUSINESS_DISCOVERY_BASE_URL.rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise BusinessDiscoveryError("Business Discovery base URL must be a valid HTTP(S) URL without embedded credentials.")
    try:
        parsed.port
    except ValueError:
        raise BusinessDiscoveryError("Business Discovery base URL has an invalid port.") from None
    return value


def _resolve_api_url(base_url, returned_url, *, field="job response"):
    if not isinstance(returned_url, str) or not returned_url.strip():
        raise BusinessDiscoveryError(f"Business Discovery omitted the required {field} URL.")
    resolved = urljoin(base_url.rstrip("/") + "/", returned_url.strip())
    base, url = urlparse(base_url), urlparse(resolved)
    if (
        url.scheme != base.scheme or url.hostname != base.hostname or url.port != base.port
        or url.username or url.password or url.fragment
    ):
        raise BusinessDiscoveryError("Business Discovery returned an unsafe job URL; expected a same-origin URL without embedded credentials.")
    return resolved


def _api_error(stage, response):
    code = response.status_code
    if code in {401, 403}:
        message = f"Business Discovery rejected authentication/configuration during {stage} (HTTP {code})."
    elif code == 429:
        message = f"Business Discovery rate limited {stage} (HTTP 429)."
    else:
        message = f"Business Discovery failed during {stage} (HTTP {code})."
    return BusinessDiscoveryError(message, status_code=code, rate_limited=(code == 429))


def _json_request(client, method, url, *, stage, stats, **kwargs):
    stats.request_count += 1
    try:
        response = client.request(method, url, **kwargs)
    except httpx.TransportError as exc:
        raise BusinessDiscoveryError(f"Business Discovery connection failed during {stage} ({type(exc).__name__}).") from None
    if response.status_code >= 400:
        raise _api_error(stage, response)
    try:
        payload = response.json()
    except ValueError:
        raise BusinessDiscoveryError(f"Business Discovery returned malformed JSON during {stage}.") from None
    if not isinstance(payload, dict):
        raise BusinessDiscoveryError(f"Business Discovery returned an unexpected response during {stage}.")
    return payload


def _request_body(job):
    province = "ایران" if job.geographic_scope_type == SearchJob.ScopeType.IRAN else job.geographic_scope_name
    return {"keyword": job.trade_name, "province": province, "count": None}


def _create_remote_job(client, job, base_url, headers, stats):
    import hashlib

    idempotency_key = hashlib.sha256(f"info-extractor:{job.pk}".encode("utf-8")).hexdigest()
    payload = _json_request(
        client, "POST", f"{base_url}/v1/discover", stage="job creation", stats=stats,
        headers={**headers, "Idempotency-Key": idempotency_key}, json=_request_body(job),
    )
    if payload.get("schema_version") not in (None, 2, 4):
        raise BusinessDiscoveryError("Business Discovery returned an unsupported API schema version.")
    remote_id = payload.get("job_id")
    if not isinstance(remote_id, (str, int)) or not str(remote_id).strip():
        raise BusinessDiscoveryError("Business Discovery did not return a job ID.")
    urls = {name: _resolve_api_url(base_url, payload.get(f"{name}_url"))
            for name in ("events", "status", "result")}
    urls["stop"] = _resolve_api_url(base_url, payload.get("stop_url") or payload.get("stop"))
    return {"job_id": str(remote_id), **urls, "last_event_id": ""}


def _decision_api_url(base_url, remote, event_data):
    """Use the returned URL, or the documented v4 route when only it is omitted."""
    returned_url = event_data.get("decision_url")
    if isinstance(returned_url, str) and returned_url.strip():
        return _resolve_api_url(base_url, returned_url, field="decision_url")
    decision_id = event_data.get("decision_id")
    if not isinstance(decision_id, (str, int)) or not str(decision_id).strip():
        raise BusinessDiscoveryError("Business Discovery url_completed event omitted both decision_url and decision_id.")
    # v4 documents POST /v1/jobs/{job_id}/decisions/{decision_id}. This
    # supports deployments that omit the redundant decision_url field.
    job_id = quote(str(remote.get("job_id") or ""), safe="")
    encoded_decision_id = quote(str(decision_id), safe="")
    if not job_id:
        raise BusinessDiscoveryError("Business Discovery decision cannot be routed because the remote job ID is missing.")
    canonical = f"/v1/jobs/{job_id}/decisions/{encoded_decision_id}"
    return _resolve_api_url(base_url, canonical, field="decision_url")


def _client_timeout():
    return httpx.Timeout(
        connect=settings.BUSINESS_DISCOVERY_CONNECT_TIMEOUT,
        read=settings.BUSINESS_DISCOVERY_READ_TIMEOUT,
        write=settings.BUSINESS_DISCOVERY_CONNECT_TIMEOUT,
        pool=settings.BUSINESS_DISCOVERY_CONNECT_TIMEOUT,
    )


def _checkpoint(execution, remote):
    value = dict(execution.checkpoint or {})
    value["business_discovery"] = dict(remote)
    execution.checkpoint = value
    execution.save(update_fields=["checkpoint"])


def _checkpoint_progress(execution, remote, stats, event_id=None):
    if event_id is not None:
        remote["last_event_id"] = event_id
    remote["progress"] = {
        "request_count": stats.request_count,
        "event_count": stats.event_count,
        "reconnect_count": stats.reconnect_count,
        "malformed_event_count": stats.malformed_event_count,
        "contact_error_count": stats.contact_error_count,
        "warning_count": stats.warning_count,
        "valid_numbers_seen": stats.valid_numbers_seen,
        "contacts_created": stats.contacts_created,
        "records_received": stats.records_received,
        "duplicates": stats.duplicates,
        "successful_websites": sorted(stats.successful_websites),
    }
    _checkpoint(execution, remote)


def _deliver_pending_decision(client, execution, remote, headers, stats):
    pending = remote.get("pending_decision")
    if not isinstance(pending, dict):
        return
    decision_url = _resolve_api_url(_base_url(), pending.get("decision_url"))
    value = bool(pending.get("value"))
    decision_id = str(pending.get("decision_id") or "")
    if not decision_id:
        raise BusinessDiscoveryError("Business Discovery url_completed event omitted decision_id.")
    body = b"true" if value else b"false"
    for attempt in range(5):
        try:
            stats.request_count += 1
            response = client.post(
                decision_url, content=body,
                headers={**headers, "Content-Type": "application/json", "Idempotency-Key": decision_id},
            )
            if response.status_code >= 400:
                raise _api_error("URL approval decision", response)
            break
        except (httpx.TransportError, BusinessDiscoveryError) as exc:
            if isinstance(exc, BusinessDiscoveryError) and exc.status_code in {400, 401, 403, 404, 409}:
                raise
            if attempt == 4:
                raise BusinessDiscoveryError(
                    f"Business Discovery decision delivery is pending durable retry ({type(exc).__name__}).",
                    rate_limited=True,
                ) from None
            time.sleep(min(2 ** attempt, 8))
    event_id = str(pending.get("event_id") or "")
    if not value:
        # A false URL decision is itself the graceful stop instruction.
        remote["stop_requested"] = True
    remote.pop("pending_decision", None)
    if event_id:
        remote["last_event_id"] = event_id
    _checkpoint_progress(execution, remote, stats)


def _is_locally_cancelled(job_id):
    return SearchJob.objects.filter(pk=job_id, status=SearchJob.Status.CANCELLED).exists()


def _site_key(url):
    return _root_website(url).lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")


def _records_from_result(payload):
    """Read the v4 authoritative flat result collection."""
    if not isinstance(payload, dict):
        return []
    root = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    items = root.get("results")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    return []


def _persist_website_result(job, record, stats):
    """Persist one v4 URL result while enforcing the shared exact target."""
    website_url = record.get("website_url") or ""
    website = _root_website(website_url)
    business_name = str(record.get("business_name") or record.get("name") or record.get("page_title") or "")[:255]
    address = str(record.get("address") or "")[:2000]
    description = short_business_description(record.get("description") or record.get("page_description") or "", 1000)
    stats.records_received += 1
    normalized = normalize_iranian_mobile(record.get("number"))
    if not normalized:
        return
    stats.valid_numbers_seen += 1
    source_url = record.get("source_url", "")
    source_url = source_url if isinstance(source_url, str) and _public_http_url(source_url) else ""
    try:
        contact, created = persist_job_contact(
            job, normalized, source_name="web", defaults={
                "website": website, "evidence_url": source_url[:1000],
                "business_name": business_name, "address": address,
                "description": description,
            },
        )
        stats.contacts_created += int(created)
        stats.duplicates += int(contact is not None and not created)
    except Exception:
        stats.contact_error_count += 1
        logger.warning("Could not persist one Business Discovery contact for job %s", job.pk)


def _request_remote_stop(client, remote, headers, stats):
    with stats.stop_lock:
        if remote.get("stop_requested"):
            return
        _json_request(client, "POST", remote["stop"], stage="graceful stop", stats=stats,
                      headers={**headers, "Accept": "application/json"})
        remote["stop_requested"] = True


def _status_value(payload):
    value = payload.get("status")
    if not value and isinstance(payload.get("job"), dict):
        value = payload["job"].get("status")
    if isinstance(value, dict):
        value = value.get("status")
    return str(value or "").strip().lower()


_REMOTE_DIAGNOSTIC_FIELDS = (
    "reason", "current_stage", "stage", "query_count", "query_index",
    "discovered_page_count", "processed_page_count", "successful_page_count",
    "successful_results", "total_unique_mobile_numbers", "queued_url_count",
    "seen_url_count", "current_batch_index", "current_batch_url_count",
    "batch_number", "search_exhausted", "search_retry_at",
)


def _remote_diagnostics(payload):
    """Keep bounded operational metadata only; never copy remote result rows."""
    if not isinstance(payload, dict):
        return {}
    result = {}
    for key in _REMOTE_DIAGNOSTIC_FIELDS:
        value = payload.get(key)
        if isinstance(value, (bool, int, float)):
            result[key] = value
        elif isinstance(value, str):
            result[key] = value[:250]
    for key in ("warnings", "errors"):
        values = payload.get(key)
        if not isinstance(values, list):
            continue
        clean = []
        for item in values[:10]:
            if isinstance(item, str):
                clean.append(item[:500])
            elif isinstance(item, dict):
                entry = {}
                for field in ("stage", "message", "error"):
                    value = item.get(field)
                    if isinstance(value, (str, int, float)):
                        entry[field] = str(value)[:500]
                if entry:
                    clean.append(entry)
        result[key] = clean
    return result


def _empty_completion_message(remote):
    details = remote.get("final_diagnostics") or {}
    reason = details.get("reason") or (remote.get("terminal_event") or {}).get("reason")
    discovered = details.get("discovered_page_count")
    processed = details.get("processed_page_count")
    warnings = details.get("warnings") or []
    if reason == "search_exhausted" and discovered == 0:
        message = "جست‌وجوی وب پایان یافت، اما هیچ وب‌سایت کاندیدی پیدا نشد؛ عبارت‌های جست‌وجوی تنظیم‌شده به پایان رسیدند."
    elif discovered == 0:
        message = "جست‌وجوی وب پایان یافت، اما وب‌سایت کاندیدی پیدا نشد."
    else:
        message = "جست‌وجوی وب پایان یافت، اما شماره موبایل معتبری برنگرداند."
    if isinstance(discovered, int):
        message += f" وب‌سایت‌های کشف‌شده: {discovered}."
    if isinstance(processed, int):
        message += f" وب‌سایت‌های بررسی‌شده: {processed}."
    if reason:
        message += f" علت پایان سرویس: {str(reason)[:120]}."
    if warnings:
        first = warnings[0]
        if isinstance(first, dict):
            first = first.get("message") or first.get("error") or ""
        if first:
            message += f" هشدار سرویس: {str(first)[:400]}"
    return message


def _save_stats(execution, stats, remote, terminal_state, *, failed=False, cancelled=False):
    execution.request_count = stats.request_count
    execution.result_count = stats.records_received
    execution.error_count = stats.malformed_event_count + stats.contact_error_count + int(failed)
    execution.completed_at = timezone.now()
    diagnostics = dict(execution.diagnostics or {})
    diagnostics["business_discovery"] = {
        "remote_job_id": remote.get("job_id", ""),
        "event_count": stats.event_count,
        "reconnect_count": stats.reconnect_count,
        "successful_website_count": len(stats.successful_websites),
        "valid_phone_values_seen": stats.valid_numbers_seen,
        "contacts_created": stats.contacts_created,
        "records_received": stats.records_received,
        "duplicates": stats.duplicates,
        "malformed_event_count": stats.malformed_event_count,
        "contact_error_count": stats.contact_error_count,
        "warning_count": stats.warning_count,
        "stop_error": remote.get("stop_error", ""),
        "terminal_state": terminal_state,
        "terminal_event": _remote_diagnostics(remote.get("terminal_event")),
        "final": _remote_diagnostics(remote.get("final_diagnostics")),
    }
    execution.diagnostics = diagnostics
    if cancelled:
        execution.status = SourceExecution.Status.CANCELLED
        execution.error_type = ""
        execution.error_details = ""
    elif terminal_state == "stopped":
        execution.status = SourceExecution.Status.STOPPED
        execution.error_type = "global_target_reached"
        execution.error_details = "Remote discovery stopped gracefully after the global unique-mobile target was reached."
    elif failed:
        execution.status = SourceExecution.Status.PARTIAL if JobContact.objects.filter(search_job_id=execution.search_job_id).exists() else SourceExecution.Status.FAILED
        execution.error_type = "remote_job_failed" if terminal_state in {"failed", "cancelled", "canceled"} else "remote_job_incomplete"
        if not execution.error_details:
            execution.error_details = "Business Discovery did not reach a successful terminal state."
    elif stats.malformed_event_count or stats.contact_error_count:
        execution.status = SourceExecution.Status.PARTIAL
        execution.error_type = "record_or_event_error"
        execution.error_details = "Some Business Discovery events or contacts could not be processed; final results were reconciled."
    else:
        execution.status = SourceExecution.Status.COMPLETED
        execution.error_type = ""
        execution.error_details = (
            _empty_completion_message(remote)
            if stats.records_received == 0 else ""
        )
    execution.save(update_fields=[
        "request_count", "result_count", "error_count", "completed_at", "diagnostics",
        "status", "error_type", "error_details",
    ])


def run_business_discovery_lane(job: SearchJob, execution: SourceExecution) -> int:
    """Run one remote job, persist SSE phones incrementally, and reconcile its result."""
    execution.status = SourceExecution.Status.RUNNING
    execution.started_at = execution.last_attempt_at = timezone.now()
    execution.save(update_fields=["status", "started_at", "last_attempt_at"])
    stats = LaneStats()
    remote = {}
    terminal_state = ""
    base_url = ""
    stop_monitor = threading.Event()
    monitor_thread = None
    try:
        if not settings.WEB_SEARCH_ENABLED:
            execution.status = SourceExecution.Status.SKIPPED
            execution.completed_at = timezone.now()
            execution.error_details = "Web discovery lane is disabled."
            execution.save(update_fields=["status", "completed_at", "error_details"])
            return job.contacts.count()
        if not settings.BUSINESS_DISCOVERY_API_KEY:
            raise BusinessDiscoveryError("BUSINESS_DISCOVERY_API_KEY is not configured.")
        base_url = _base_url()
        headers = {
            "Authorization": f"Bearer {settings.BUSINESS_DISCOVERY_API_KEY}",
            "Accept": "application/json",
        }
        timeout = _client_timeout()
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            saved_remote = (execution.checkpoint or {}).get("business_discovery")
            if isinstance(saved_remote, dict) and saved_remote.get("job_id"):
                remote = dict(saved_remote)
                remote.setdefault("stop", f"/v1/jobs/{remote['job_id']}/stop")
                for key in ("events", "status", "result", "stop"):
                    remote[key] = _resolve_api_url(base_url, remote.get(key))
                progress = remote.get("progress") if isinstance(remote.get("progress"), dict) else {}
                stats.request_count = max(0, int(progress.get("request_count", 0)))
                stats.event_count = max(0, int(progress.get("event_count", 0)))
                stats.reconnect_count = max(0, int(progress.get("reconnect_count", 0)))
                stats.malformed_event_count = max(0, int(progress.get("malformed_event_count", 0)))
                stats.contact_error_count = max(0, int(progress.get("contact_error_count", 0)))
                stats.warning_count = max(0, int(progress.get("warning_count", 0)))
                stats.valid_numbers_seen = max(0, int(progress.get("valid_numbers_seen", 0)))
                stats.contacts_created = max(0, int(progress.get("contacts_created", 0)))
                stats.records_received = max(0, int(progress.get("records_received", 0)))
                stats.duplicates = max(0, int(progress.get("duplicates", 0)))
                prior_sites = progress.get("successful_websites", [])
                stats.successful_websites = set(item for item in prior_sites if isinstance(item, str)) if isinstance(prior_sites, list) else set()
            else:
                remote = _create_remote_job(client, job, base_url, headers, stats)
                _checkpoint_progress(execution, remote, stats)

            # A prior worker may have delivered the decision but lost its response.
            # The same ID and Boolean are idempotent, so retry before reading SSE.
            _deliver_pending_decision(client, execution, remote, headers, stats)

            def monitor_global_stop():
                # MCP lanes may reach the global target while this thread is blocked
                # in SSE waiting for the next remote event. Observe shared DB state
                # independently, then ask the remote service to stop gracefully.
                while not stop_monitor.wait(1.0):
                    target_met = JobContact.objects.filter(search_job_id=job.pk).count() >= job.requested_phone_count
                    if not target_met and not _is_locally_cancelled(job.pk):
                        continue
                    for attempt in range(3):
                        try:
                            _request_remote_stop(client, remote, headers, stats)
                            return
                        except BusinessDiscoveryError as exc:
                            logger.warning("Business Discovery stop request failed for job %s (%s)", job.pk, type(exc).__name__)
                            if exc.status_code in {401, 403, 404} or attempt == 2:
                                remote["stop_error"] = f"HTTP {exc.status_code}" if exc.status_code else type(exc).__name__
                                stats.warning_count += 1
                                return
                            if stop_monitor.wait(0.5 * (attempt + 1)):
                                return

            monitor_thread = threading.Thread(target=monitor_global_stop, name=f"bd-stop-{job.pk}", daemon=True)
            monitor_thread.start()

            last_event_id = str(remote.get("last_event_id") or "")
            max_reconnects = settings.BUSINESS_DISCOVERY_MAX_RECONNECTS
            while not terminal_state:
                if _is_locally_cancelled(job.pk) and not remote.get("stop_requested"):
                    _request_remote_stop(client, remote, headers, stats)
                    _checkpoint_progress(execution, remote, stats)
                stream_headers = {**headers, "Accept": "text/event-stream"}
                if last_event_id:
                    stream_headers["Last-Event-ID"] = last_event_id
                try:
                    stats.request_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    with client.stream("GET", remote["events"], headers=stream_headers) as response:
                        if response.status_code >= 400:
                            raise _api_error("event stream", response)
                        for event in iter_sse_events(response.iter_lines()):
                            stats.event_count += 1
                            try:
                                data = json.loads(event.data)
                            except (TypeError, ValueError):
                                stats.malformed_event_count += 1
                                last_event_id = event.event_id
                                _checkpoint_progress(execution, remote, stats, last_event_id)
                                continue
                            if not isinstance(data, dict):
                                stats.malformed_event_count += 1
                                last_event_id = event.event_id
                                _checkpoint_progress(execution, remote, stats, last_event_id)
                                continue
                            event_type = event.event.strip().lower()
                            if event_type in {"job_completed", "job_failed", "job_stopped"}:
                                remote["terminal_event"] = _remote_diagnostics(data)
                            if event_type == "warning":
                                stats.warning_count += 1
                            if event_type == "url_completed":
                                records = data.get("results")
                                if isinstance(records, list):
                                    for record in records:
                                        if not isinstance(record, dict):
                                            stats.malformed_event_count += 1
                                            continue
                                        key = _site_key(record.get("website_url") or "")
                                        if key:
                                            stats.successful_websites.add(key)
                                        _persist_website_result(job, record, stats)
                                decision_id = data.get("decision_id")
                                decision_url = _decision_api_url(base_url, remote, data)
                                should_continue = (
                                    not _is_locally_cancelled(job.pk)
                                    and JobContact.objects.filter(search_job_id=job.pk).count() < job.requested_phone_count
                                )
                                remote["pending_decision"] = {
                                    "decision_id": str(decision_id or ""),
                                    "decision_url": decision_url,
                                    "value": bool(should_continue),
                                    "event_id": event.event_id,
                                }
                                # Persist the intended Boolean before network delivery;
                                # do not advance Last-Event-ID until the POST succeeds.
                                _checkpoint_progress(execution, remote, stats)
                                _deliver_pending_decision(client, execution, remote, headers, stats)
                            locally_cancelled = _is_locally_cancelled(job.pk)
                            if ((locally_cancelled or JobContact.objects.filter(search_job_id=job.pk).count() >= job.requested_phone_count)
                                    and not remote.get("stop_requested")
                                    ):
                                _request_remote_stop(client, remote, headers, stats)
                            if event_type in {"job_completed", "job_failed", "job_stopped"}:
                                terminal_state = {"job_completed": "completed", "job_failed": "failed", "job_stopped": "stopped"}[event_type]
                            if event_type != "url_completed":
                                last_event_id = event.event_id
                                _checkpoint_progress(execution, remote, stats, last_event_id)
                            else:
                                last_event_id = str(remote.get("last_event_id") or last_event_id)
                            if terminal_state:
                                break
                    if terminal_state:
                        break
                    if _is_locally_cancelled(job.pk) and not remote.get("stop_requested"):
                        _request_remote_stop(client, remote, headers, stats)
                    # EOF without a terminal event: inspect the job, then resume from Last-Event-ID.
                    status_payload = _json_request(
                        client, "GET", remote["status"], stage="job status", stats=stats,
                        headers={**headers, "Accept": "application/json"},
                    )
                    terminal_state = _status_value(status_payload)
                    if terminal_state in _TERMINAL_STATES:
                        break
                    terminal_state = ""
                except BusinessDiscoveryError as exc:
                    if exc.status_code in {401, 403, 429} or stats.reconnect_count >= max_reconnects:
                        raise
                    stats.reconnect_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    terminal_state = ""
                    time.sleep(min(0.25 * stats.reconnect_count, 1.0))
                except httpx.TransportError as exc:
                    if stats.reconnect_count >= max_reconnects:
                        raise BusinessDiscoveryError(f"Business Discovery event stream disconnected ({type(exc).__name__}); reconnect limit reached.") from None
                    stats.reconnect_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    time.sleep(min(0.25 * stats.reconnect_count, 1.0))

            # Fetch authoritative results even after job_failed so any completed websites are retained.
            final_payload = _json_request(
                client, "GET", remote["result"], stage="final result", stats=stats,
                headers={**headers, "Accept": "application/json"},
            )
            remote["final_diagnostics"] = _remote_diagnostics(final_payload)
            final_status = _status_value(final_payload)
            if final_status and final_status not in _TERMINAL_STATES:
                raise BusinessDiscoveryError("Business Discovery final result was returned before reaching a terminal state.")
            for record in _records_from_result(final_payload):
                key = _site_key(record.get("website_url") or record.get("url") or "")
                if key:
                    stats.successful_websites.add(key)
                _persist_website_result(job, record, stats)

        failed = terminal_state not in {"completed", "complete", "stopped"}
        if terminal_state in {"failed", "cancelled", "canceled"}:
            execution.error_details = "Business Discovery reported that the remote job did not complete successfully."
        _save_stats(execution, stats, remote, terminal_state, failed=failed,
                    cancelled=_is_locally_cancelled(job.pk))
        return job.contacts.count()
    except BusinessDiscoveryError as exc:
        logger.warning("Business Discovery web lane failed for job %s: %s", job.pk, str(exc))
        _save_stats(execution, stats, remote, terminal_state or "error", failed=True)
        if exc.rate_limited:
            execution.status = SourceExecution.Status.RATE_LIMITED
            execution.cooldown_until = timezone.now() + timedelta(minutes=1)
        execution.error_type = "rate_limit" if exc.rate_limited else "business_discovery_error"
        execution.error_details = str(exc)[:2000]
        execution.save(update_fields=["status", "error_type", "error_details", "cooldown_until"])
        return job.contacts.count()
    except Exception as exc:
        logger.exception("Unexpected Business Discovery failure for job %s", job.pk)
        _save_stats(execution, stats, remote, terminal_state or "error", failed=True)
        execution.error_type = "business_discovery_error"
        execution.error_details = f"Business Discovery stopped after an internal error ({type(exc).__name__})."
        execution.save(update_fields=["error_type", "error_details"])
        return job.contacts.count()
    finally:
        stop_monitor.set()
        if monitor_thread and monitor_thread.is_alive():
            monitor_thread.join(timeout=2)
