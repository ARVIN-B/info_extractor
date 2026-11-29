"""Client for the remote incremental Business Discovery API."""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from email.utils import parsedate_to_datetime
from datetime import timedelta
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone

from .models import JobContact, SearchJob, SourceExecution
from .aggregation import persist_job_contact
from .normalization import normalize_iranian_mobile, short_business_description
from .web_search import _public_http_url, _root_website

logger = logging.getLogger(__name__)
_TERMINAL_STATES = {"completed", "complete", "failed", "cancelled", "canceled", "stopped"}


class BusinessDiscoveryError(RuntimeError):
    def __init__(self, message, *, status_code=None, rate_limited=False, retry_after_seconds=None):
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited
        self.retry_after_seconds = retry_after_seconds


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
    processed_number_hashes: set[str] = field(default_factory=set)
    stop_lock: object = field(default_factory=threading.Lock, repr=False)
    checkpoint_lock: object = field(default_factory=threading.Lock, repr=False)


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


def _retry_after_seconds(response):
    value = response.headers.get("Retry-After", "")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def _api_error(stage, response):
    code = response.status_code
    retry_after = _retry_after_seconds(response)
    if code in {401, 403}:
        message = f"Business Discovery rejected authentication/configuration during {stage} (HTTP {code})."
    elif code == 429:
        message = f"Business Discovery rate limited {stage} (HTTP 429)."
    else:
        message = f"Business Discovery failed during {stage} (HTTP {code})."
    return BusinessDiscoveryError(
        message, status_code=code, rate_limited=(code == 429), retry_after_seconds=retry_after,
    )


def _is_retryable_error(exc):
    return (
        exc.status_code in {408, 425, 429}
        or (exc.status_code is not None and 500 <= exc.status_code <= 599)
        or exc.status_code is None
    )


def _retry_delay(attempt, exc=None):
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after is not None:
        return max(float(retry_after), 0.1)
    return min(60.0, 2.0 ** min(max(int(attempt), 0), 6)) * random.uniform(0.8, 1.2)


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
        raise BusinessDiscoveryError(
            f"Business Discovery returned malformed JSON during {stage}.", status_code=response.status_code,
        ) from None
    if not isinstance(payload, dict):
        raise BusinessDiscoveryError(
            f"Business Discovery returned an unexpected response during {stage}.", status_code=response.status_code,
        )
    return payload


def _retrying_json_request(client, method, url, *, stage, stats, execution, remote, **kwargs):
    attempt = 0
    while True:
        try:
            return _json_request(client, method, url, stage=stage, stats=stats, **kwargs)
        except BusinessDiscoveryError as exc:
            if not _is_retryable_error(exc):
                raise
            attempt += 1
            remote["transient_retry_count"] = int(remote.get("transient_retry_count", 0)) + 1
            remote["last_transient_error"] = f"HTTP {exc.status_code}" if exc.status_code else type(exc).__name__
            delay = _retry_delay(attempt - 1, exc)
            remote["last_retry_after"] = (timezone.now() + timedelta(seconds=delay)).isoformat()
            _checkpoint_progress(execution, remote, stats)
            logger.warning("Business Discovery %s failed; retrying in %.1f seconds (%s)", stage, delay, type(exc).__name__)
            time.sleep(delay)


def _request_body(job):
    province = "ایران" if job.geographic_scope_type == SearchJob.ScopeType.IRAN else job.geographic_scope_name
    return {"keyword": job.trade_name, "province": province, "count": None}


def _create_remote_job(client, job, base_url, headers, stats, execution=None):
    import hashlib

    idempotency_key = hashlib.sha256(f"info-extractor:{job.pk}".encode("utf-8")).hexdigest()
    request = _retrying_json_request if execution is not None else _json_request
    kwargs = {"stage": "job creation", "stats": stats,
              "headers": {**headers, "Idempotency-Key": idempotency_key}, "json": _request_body(job)}
    if execution is not None:
        kwargs.update(execution=execution, remote={})
    payload = request(client, "POST", f"{base_url}/v1/discover", **kwargs)
    schema_version = payload.get("schema_version")
    if schema_version not in (None, 2, 3, 4):
        raise BusinessDiscoveryError("Business Discovery returned an unsupported API schema version.")
    remote_id = payload.get("job_id")
    if not isinstance(remote_id, (str, int)) or not str(remote_id).strip():
        raise BusinessDiscoveryError("Business Discovery did not return a job ID.")
    urls = {name: _resolve_api_url(base_url, payload.get(f"{name}_url"))
            for name in ("events", "status", "result")}
    urls["stop"] = _resolve_api_url(base_url, payload.get("stop_url") or payload.get("stop"))
    return {"job_id": str(remote_id), "schema_version": schema_version, **urls, "last_event_id": ""}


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
    with stats.checkpoint_lock:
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
            "processed_number_hashes": sorted(stats.processed_number_hashes),
        }
        _checkpoint(execution, remote)


def _migrate_pending_decision(client, execution, remote, headers, stats):
    """Translate a v4 checkpoint to automatic execution without losing its cursor."""
    pending = remote.get("pending_decision")
    if not isinstance(pending, dict):
        return
    event_id = str(pending.get("event_id") or "")
    if not bool(pending.get("value")):
        if remote.get("stop_retry_disabled"):
            raise BusinessDiscoveryError("The saved stop request cannot be retried because the remote API rejected it permanently.")
        while True:
            retry_after = remote.get("stop_retry_after")
            if isinstance(retry_after, (int, float)) and retry_after > time.time():
                time.sleep(retry_after - time.time())
            delay = _attempt_remote_stop(client, execution, remote, headers, stats, execution.search_job_id)
            if delay is None:
                break
            if delay < 0:
                raise BusinessDiscoveryError(
                    "Could not translate the saved stop decision; the checkpoint remains available for recovery."
                )
            time.sleep(delay)
    # A legacy true decision is safe to retire: its URL results were persisted
    # before the pending decision was checkpointed by the old client.
    remote.pop("pending_decision", None)
    if event_id:
        remote["last_event_id"] = event_id
    _checkpoint_progress(execution, remote, stats)


def _is_locally_cancelled(job_id):
    return SearchJob.objects.filter(pk=job_id, status=SearchJob.Status.CANCELLED).exists()


def _site_key(url):
    return _root_website(url).lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")


def _records_from_result(payload):
    """Read the API's authoritative flat result collection."""
    if not isinstance(payload, dict):
        return []
    root = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    items = root.get("results")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    return []


def _persist_website_result(job, record, stats):
    """Persist one remote record once, using the shared exact-target aggregator."""
    website_url = record.get("website_url") or ""
    website = _root_website(website_url)
    business_name = str(record.get("business_name") or record.get("name") or record.get("page_title") or "")[:255]
    address = str(record.get("address") or "")[:2000]
    description = short_business_description(record.get("description") or record.get("page_description") or "", 1000)
    normalized = normalize_iranian_mobile(record.get("number"))
    if not normalized:
        return
    import hashlib

    number_hash = hashlib.sha256(normalized.encode("ascii")).hexdigest()
    if number_hash in stats.processed_number_hashes:
        return
    source_url = record.get("source_url", "")
    source_url = source_url if isinstance(source_url, str) and _public_http_url(source_url) else ""
    contact, created = persist_job_contact(
        job, normalized, source_name="web", defaults={
            "website": website, "evidence_url": source_url[:1000],
            "business_name": business_name, "address": address,
            "description": description,
        },
    )
    stats.processed_number_hashes.add(number_hash)
    stats.records_received += 1
    stats.valid_numbers_seen += 1
    stats.contacts_created += int(created)
    stats.duplicates += int(contact is not None and not created)
    return contact, created


def _request_remote_stop(client, execution, remote, headers, stats):
    with stats.stop_lock:
        if remote.get("stop_requested"):
            return True
        stats.request_count += 1
        try:
            response = client.post(
                remote["stop"], headers={**headers, "Accept": "application/json"},
            )
        except httpx.TransportError as exc:
            raise BusinessDiscoveryError(
                f"Business Discovery connection failed during graceful stop ({type(exc).__name__})."
            ) from None
        if response.status_code >= 400:
            raise _api_error("graceful stop", response)
        if response.status_code != 202:
            raise BusinessDiscoveryError(
                f"Business Discovery returned HTTP {response.status_code} instead of 202 for graceful stop.",
                status_code=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError:
            raise BusinessDiscoveryError(
                "Business Discovery returned malformed JSON for graceful stop.", status_code=202,
            ) from None
        if not isinstance(payload, dict):
            raise BusinessDiscoveryError(
                "Business Discovery returned an unexpected graceful-stop response.", status_code=202,
            )
        status = _status_value(payload)
        if payload.get("stop_requested") is not True and status not in _TERMINAL_STATES:
            raise BusinessDiscoveryError(
                "Business Discovery did not confirm that the stop request was accepted.", status_code=202,
            )
        # HTTP 202 acknowledges the request; only a later SSE/status response
        # confirms that remote processing has actually reached a terminal state.
        remote["stop_requested"] = True
        remote["stop_response_status"] = status
        remote["stop_requested_at"] = timezone.now().isoformat()
        remote.pop("stop_retry_after", None)
        remote.pop("stop_error", None)
        _checkpoint_progress(execution, remote, stats)
        return True


def _attempt_remote_stop(client, execution, remote, headers, stats, job_id):
    if remote.get("stop_requested"):
        return None
    if remote.get("stop_retry_disabled"):
        return -1
    retry_after = remote.get("stop_retry_after")
    if isinstance(retry_after, (int, float)) and retry_after > time.time():
        return retry_after - time.time()
    attempt = int(remote.get("stop_attempts", 0))
    remote["stop_attempts"] = attempt + 1
    try:
        _request_remote_stop(client, execution, remote, headers, stats)
        return None
    except BusinessDiscoveryError as exc:
        remote["stop_error"] = f"HTTP {exc.status_code}" if exc.status_code else type(exc).__name__
        if not _is_retryable_error(exc):
            remote.pop("stop_retry_after", None)
            remote["stop_retry_disabled"] = True
            _checkpoint_progress(execution, remote, stats)
            stats.warning_count += 1
            logger.error("Business Discovery stop request for job %s failed permanently (%s)", job_id, remote["stop_error"])
            return -1
        delay = _retry_delay(attempt, exc)
        remote["stop_retry_after"] = time.time() + delay
        _checkpoint_progress(execution, remote, stats)
        logger.warning(
            "Business Discovery stop request for job %s failed; retrying in %.1f seconds (%s)",
            job_id, delay, type(exc).__name__,
        )
        return delay


def _status_value(payload):
    value = payload.get("status")
    if not value and isinstance(payload.get("job"), dict):
        value = payload["job"].get("status")
    if isinstance(value, dict):
        value = value.get("status")
    return str(value or "").strip().lower()


_REMOTE_DIAGNOSTIC_FIELDS = (
    "status", "reason", "completion_reason", "current_stage", "current_phase", "stage", "query_count", "query_index",
    "current_query", "current_query_index", "next_search_page", "retry_at", "last_checkpoint_at",
    "discovered_page_count", "processed_page_count", "successful_page_count",
    "successful_results", "total_unique_mobile_numbers", "queued_url_count",
    "seen_url_count", "current_batch_index", "current_batch_url_count", "batch_url_count",
    "batch_processed_count", "batch_failed_count", "batch_size", "batch_number",
    "search_exhausted", "stop_requested", "stop_attempts", "stop_response_status",
    "stop_requested_at", "stop_retry_after", "stop_retry_disabled", "stop_error",
    "transient_retry_count", "last_transient_error", "last_retry_after",
)

_SEARCH_DIAGNOSTIC_FIELDS = (
    "query_count", "queries_attempted", "queries_consumed", "queries_exhausted",
    "current_query_index", "search_exhausted", "pages", "raw_results", "valid_urls",
    "new_urls", "duplicate_urls", "rejected_urls",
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
    search = payload.get("search_diagnostics")
    if isinstance(search, dict):
        result["search_diagnostics"] = {
            key: value for key, value in search.items()
            if key in _SEARCH_DIAGNOSTIC_FIELDS and isinstance(value, (bool, int, float, str))
        }
    query_diagnostics = payload.get("query_diagnostics")
    if isinstance(query_diagnostics, dict):
        queries = {}
        for index, (query, details) in enumerate(query_diagnostics.items()):
            if index >= 20:
                break
            if not isinstance(query, str) or not isinstance(details, dict):
                continue
            safe = {}
            for key in ("status", "next_page", "exhausted", "last_error", "retry_at"):
                value = details.get(key)
                if isinstance(value, (bool, int, float, str)):
                    safe[key] = str(value)[:300] if isinstance(value, str) else value
            totals = details.get("totals")
            if isinstance(totals, dict):
                safe["totals"] = {key: value for key, value in totals.items()
                                  if key in _SEARCH_DIAGNOSTIC_FIELDS and isinstance(value, (bool, int, float))}
            queries[query[:200]] = safe
        result["query_diagnostics"] = queries
    memory = payload.get("memory_pause")
    if isinstance(memory, dict):
        safe_memory = {}
        for key in ("reason", "paused_at"):
            value = memory.get(key)
            if isinstance(value, (str, int, float)):
                safe_memory[key] = str(value)[:300] if isinstance(value, str) else value
        snapshot = memory.get("snapshot")
        if isinstance(snapshot, dict):
            safe_memory["snapshot"] = {
                key: value for key, value in snapshot.items()
                if key in {"host_available_mb", "cgroup_current_mb", "cgroup_limit_mb", "budget_mb", "available_floor_mb", "under_pressure"}
                and isinstance(value, (bool, int, float, type(None)))
            }
        result["memory_pause"] = safe_memory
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
    search = details.get("search_diagnostics") or {}
    warnings = details.get("warnings") or []
    if reason == "search_exhausted" and discovered == 0:
        message = "Web discovery exhausted its search space without finding candidate websites."
    elif discovered == 0:
        message = "Web discovery finished without finding candidate websites."
    else:
        message = "Web discovery finished without returning a valid mobile number."
    if isinstance(discovered, int):
        message += f" Discovered websites: {discovered}."
    if isinstance(processed, int):
        message += f" Crawled websites: {processed}."
    for key, label in (("queries_attempted", "queries"), ("pages", "search pages"), ("raw_results", "raw search results")):
        value = search.get(key)
        if isinstance(value, int):
            message += f" {label}: {value}."
    if reason:
        message += f" Remote completion reason: {str(reason)[:120]}."
    if warnings:
        first = warnings[0]
        if isinstance(first, dict):
            first = first.get("message") or first.get("error") or ""
        if first:
            message += f" Remote warning: {str(first)[:400]}"
    return message


def _save_stats(execution, stats, remote, terminal_state, *, failed=False, cancelled=False):
    execution.request_count = stats.request_count
    execution.result_count = stats.records_received
    execution.error_count = stats.malformed_event_count + stats.contact_error_count + int(
        failed or bool(remote.get("stop_retry_disabled"))
    )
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
        "stop_requested": bool(remote.get("stop_requested")),
        "stop_attempts": int(remote.get("stop_attempts", 0)),
        "stop_response_status": remote.get("stop_response_status", ""),
        "stop_retry_after": remote.get("stop_retry_after"),
        "transient_retry_count": int(remote.get("transient_retry_count", 0)),
        "last_transient_error": remote.get("last_transient_error", ""),
        "last_retry_after": remote.get("last_retry_after", ""),
        "terminal_state": terminal_state,
        "terminal_event": _remote_diagnostics(remote.get("terminal_event")),
        "latest_event": _remote_diagnostics(remote.get("latest_event")),
        "latest_status": _remote_diagnostics(remote.get("latest_status")),
        "final": _remote_diagnostics(remote.get("final_diagnostics")),
    }
    execution.diagnostics = diagnostics
    if cancelled:
        execution.status = SourceExecution.Status.CANCELLED
        execution.error_type = ""
        execution.error_details = ""
    elif remote.get("stop_retry_disabled"):
        has_contacts = JobContact.objects.filter(search_job_id=execution.search_job_id).exists()
        execution.status = SourceExecution.Status.PARTIAL if has_contacts else SourceExecution.Status.FAILED
        execution.error_type = "business_discovery_config"
        execution.error_details = "Business Discovery rejected the graceful stop request; check API credentials and stop endpoint configuration."
    elif terminal_state == "stopped":
        execution.status = SourceExecution.Status.STOPPED
        target_reached = JobContact.objects.filter(search_job_id=execution.search_job_id).count() >= execution.search_job.requested_phone_count
        terminal_event = remote.get("terminal_event") or {}
        final_result = remote.get("final_diagnostics") or {}
        stop_reason = terminal_event.get("reason") or final_result.get("reason") or final_result.get("completion_reason")
        execution.error_type = "global_target_reached" if target_reached else "remote_stopped"
        execution.error_details = (
            "Remote discovery stopped after the global unique-mobile target was reached."
            if target_reached else (
                f"Remote discovery stopped before the target was reached (reason: {str(stop_reason)[:160]})."
                if stop_reason else "Remote discovery stopped before the target was reached."
            )
        )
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
                prior_hashes = progress.get("processed_number_hashes", [])
                stats.processed_number_hashes = set(
                    item for item in prior_hashes if isinstance(item, str) and len(item) == 64
                ) if isinstance(prior_hashes, list) else set()
                prior_sites = progress.get("successful_websites", [])
                stats.successful_websites = set(item for item in prior_sites if isinstance(item, str)) if isinstance(prior_sites, list) else set()
            else:
                remote = _create_remote_job(client, job, base_url, headers, stats, execution=execution)
                _checkpoint_progress(execution, remote, stats)

            _migrate_pending_decision(client, execution, remote, headers, stats)

            def monitor_global_stop():
                # MCP lanes may reach the global target while this thread is blocked
                # in SSE waiting for the next remote event. Observe shared DB state
                # independently, then ask the remote service to stop gracefully.
                while not stop_monitor.wait(1.0):
                    target_met = JobContact.objects.filter(search_job_id=job.pk).count() >= job.requested_phone_count
                    if not target_met and not _is_locally_cancelled(job.pk):
                        continue
                    if remote.get("stop_requested"):
                        return
                    if remote.get("stop_retry_disabled"):
                        return
                    retry_after = remote.get("stop_retry_after")
                    if isinstance(retry_after, (int, float)) and retry_after > time.time():
                        if stop_monitor.wait(min(retry_after - time.time(), 1.0)):
                            return
                        continue
                    delay = _attempt_remote_stop(client, execution, remote, headers, stats, job.pk)
                    if delay is None:
                        return
                    if delay < 0:
                        return
                    if stop_monitor.wait(delay):
                        return

            monitor_thread = threading.Thread(target=monitor_global_stop, name=f"bd-stop-{job.pk}", daemon=True)
            monitor_thread.start()

            if (_is_locally_cancelled(job.pk)
                    or JobContact.objects.filter(search_job_id=job.pk).count() >= job.requested_phone_count):
                _attempt_remote_stop(client, execution, remote, headers, stats, job.pk)

            last_event_id = str(remote.get("last_event_id") or "")
            while not terminal_state:
                stream_headers = {**headers, "Accept": "text/event-stream"}
                if last_event_id:
                    stream_headers["Last-Event-ID"] = last_event_id
                try:
                    stats.request_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    persistence_retry = False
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
                            remote["latest_event"] = _remote_diagnostics(data)
                            if event_type in {"job_completed", "job_failed", "job_stopped"}:
                                remote["terminal_event"] = _remote_diagnostics(data)
                            if event_type == "warning":
                                stats.warning_count += 1
                            try:
                                if event_type == "number_found":
                                    record = data.get("result")
                                    if isinstance(record, dict):
                                        key = _site_key(record.get("website_url") or record.get("source_url") or "")
                                        if key:
                                            stats.successful_websites.add(key)
                                        _persist_website_result(job, record, stats)
                                    else:
                                        stats.malformed_event_count += 1
                                elif event_type == "url_completed":
                                    # Aggregate reconciliation data is idempotent
                                    # against the incremental number_found events.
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
                                    if data.get("error"):
                                        stats.warning_count += 1
                            except DatabaseError:
                                # Keep the prior event cursor so a reconnect replays
                                # the record whose persistence did not commit.
                                persistence_retry = True
                                break
                            locally_cancelled = _is_locally_cancelled(job.pk)
                            if (locally_cancelled
                                    or JobContact.objects.filter(search_job_id=job.pk).count() >= job.requested_phone_count):
                                _attempt_remote_stop(client, execution, remote, headers, stats, job.pk)
                            if event_type in {"job_completed", "job_failed", "job_stopped"}:
                                terminal_state = {"job_completed": "completed", "job_failed": "failed", "job_stopped": "stopped"}[event_type]
                            last_event_id = event.event_id
                            _checkpoint_progress(execution, remote, stats, last_event_id)
                            if terminal_state:
                                break
                    if terminal_state:
                        break
                    if persistence_retry:
                        stats.reconnect_count += 1
                        _checkpoint_progress(execution, remote, stats)
                        time.sleep(_retry_delay(stats.reconnect_count - 1))
                        continue
                    # EOF without a terminal event: inspect the job, then resume from Last-Event-ID.
                    status_payload = _retrying_json_request(
                        client, "GET", remote["status"], stage="job status", stats=stats,
                        execution=execution, remote=remote,
                        headers={**headers, "Accept": "application/json"},
                    )
                    remote["latest_status"] = _remote_diagnostics(status_payload)
                    _checkpoint_progress(execution, remote, stats)
                    terminal_state = _status_value(status_payload)
                    if terminal_state in _TERMINAL_STATES:
                        break
                    terminal_state = ""
                except BusinessDiscoveryError as exc:
                    if not _is_retryable_error(exc):
                        raise
                    stats.reconnect_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    terminal_state = ""
                    time.sleep(_retry_delay(stats.reconnect_count - 1, exc))
                except httpx.TransportError as exc:
                    stats.reconnect_count += 1
                    _checkpoint_progress(execution, remote, stats)
                    time.sleep(_retry_delay(stats.reconnect_count - 1))

            # Fetch authoritative results even after job_failed so any completed websites are retained.
            final_payload = _retrying_json_request(
                client, "GET", remote["result"], stage="final result", stats=stats,
                execution=execution, remote=remote,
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
