"""Client for the remote incremental Business Discovery API."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import JobContact, SearchJob, SourceExecution
from .normalization import normalize_iranian_mobile, short_business_description
from .web_search import _public_http_url, _root_website

logger = logging.getLogger(__name__)
_TERMINAL_STATES = {"completed", "complete", "failed", "cancelled", "canceled"}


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


def _resolve_api_url(base_url, returned_url):
    if not isinstance(returned_url, str) or not returned_url.strip():
        raise BusinessDiscoveryError("Business Discovery returned an incomplete job response.")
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
    count = max(1, min(100, int(job.requested_phone_count or 1)))
    return {"keyword": job.trade_name, "province": province, "count": count}


def _create_remote_job(client, job, base_url, headers, stats):
    payload = _json_request(
        client, "POST", f"{base_url}/v1/discover", stage="job creation", stats=stats,
        headers=headers, json=_request_body(job),
    )
    remote_id = payload.get("job_id")
    if not isinstance(remote_id, (str, int)) or not str(remote_id).strip():
        raise BusinessDiscoveryError("Business Discovery did not return a job ID.")
    urls = {
        name: _resolve_api_url(base_url, payload.get(f"{name}_url"))
        for name in ("events", "status", "result")
    }
    return {"job_id": str(remote_id), **urls, "last_event_id": ""}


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
        "successful_websites": sorted(stats.successful_websites),
    }
    _checkpoint(execution, remote)


def _is_locally_cancelled(job_id):
    return SearchJob.objects.filter(pk=job_id, status=SearchJob.Status.CANCELLED).exists()


def _site_key(url):
    return _root_website(url).lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")


def _records_from_result(payload):
    """Accept the documented website list and simple top-level result variants."""
    if not isinstance(payload, dict):
        return []
    wrapped = payload.get("result")
    if isinstance(wrapped, list):
        return [item for item in wrapped if isinstance(item, dict)]
    root = wrapped if isinstance(wrapped, dict) else payload
    items = root.get("websites")
    if not isinstance(items, list):
        items = root.get("results")
    if isinstance(items, list):
        output = []
        for item in items:
            if not isinstance(item, dict):
                continue
            nested = item.get("result")
            output.append({**item, **(nested if isinstance(nested, dict) else {})})
        return output
    return [root] if isinstance(root.get("mobile_numbers"), list) else []


def _persist_website_result(job, record, stats):
    website_url = record.get("website_url") or record.get("url") or ""
    website = _root_website(website_url)
    business_name = str(record.get("business_name") or record.get("name") or "")[:255]
    address = str(record.get("address") or "")[:2000]
    description = short_business_description(record.get("description") or "", 1000)
    numbers = record.get("mobile_numbers")
    if not isinstance(numbers, list):
        return
    for item in numbers:
        raw_number = item.get("number") if isinstance(item, dict) else item
        normalized = normalize_iranian_mobile(raw_number)
        if not normalized:
            continue
        stats.valid_numbers_seen += 1
        source_url = item.get("source_url", "") if isinstance(item, dict) else ""
        source_url = _public_http_url(source_url) if isinstance(source_url, str) else ""
        try:
            with transaction.atomic():
                current = SearchJob.objects.select_for_update().get(pk=job.pk)
                if current.status == SearchJob.Status.CANCELLED:
                    return
                if current.contacts.count() >= current.requested_phone_count:
                    continue
                _, created = JobContact.objects.get_or_create(
                    search_job=current,
                    normalized_number=normalized,
                    defaults={
                        "source_name": "web", "website": website,
                        "evidence_url": source_url[:1000], "business_name": business_name,
                        "address": address, "description": description,
                    },
                )
                stats.contacts_created += int(created)
        except Exception:
            # A bad individual record must not discard other websites in this job.
            stats.contact_error_count += 1
            logger.warning("Could not persist one Business Discovery contact for job %s", job.pk)


def _status_value(payload):
    value = payload.get("status")
    if not value and isinstance(payload.get("job"), dict):
        value = payload["job"].get("status")
    if isinstance(value, dict):
        value = value.get("status")
    return str(value or "").strip().lower()


def _save_stats(execution, stats, remote, terminal_state, *, failed=False, cancelled=False):
    execution.request_count = stats.request_count
    execution.result_count = len(stats.successful_websites)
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
        "malformed_event_count": stats.malformed_event_count,
        "contact_error_count": stats.contact_error_count,
        "warning_count": stats.warning_count,
        "terminal_state": terminal_state,
    }
    execution.diagnostics = diagnostics
    if cancelled:
        execution.status = SourceExecution.Status.CANCELLED
        execution.error_type = ""
        execution.error_details = ""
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
        execution.error_details = ""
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
                for key in ("events", "status", "result"):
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
                prior_sites = progress.get("successful_websites", [])
                stats.successful_websites = set(item for item in prior_sites if isinstance(item, str)) if isinstance(prior_sites, list) else set()
            else:
                remote = _create_remote_job(client, job, base_url, headers, stats)
                _checkpoint_progress(execution, remote, stats)

            last_event_id = str(remote.get("last_event_id") or "")
            max_reconnects = settings.BUSINESS_DISCOVERY_MAX_RECONNECTS
            while not terminal_state:
                if _is_locally_cancelled(job.pk):
                    _save_stats(execution, stats, remote, "locally_cancelled", cancelled=True)
                    return job.contacts.count()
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
                            if _is_locally_cancelled(job.pk):
                                _save_stats(execution, stats, remote, "locally_cancelled", cancelled=True)
                                return job.contacts.count()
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
                            if event_type == "warning":
                                stats.warning_count += 1
                            if event_type == "website_completed":
                                record = data.get("result")
                                record = record if isinstance(record, dict) else {}
                                record = {**data, **record}
                                key = _site_key(record.get("website_url") or data.get("website_url") or "")
                                if key and str(data.get("status", "completed")).lower() == "completed":
                                    stats.successful_websites.add(key)
                                _persist_website_result(job, record, stats)
                            if event_type in {"job_completed", "job_failed"}:
                                terminal_state = "completed" if event_type == "job_completed" else "failed"
                            last_event_id = event.event_id
                            _checkpoint_progress(execution, remote, stats, last_event_id)
                            if terminal_state:
                                break
                    if terminal_state:
                        break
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
            for record in _records_from_result(final_payload):
                key = _site_key(record.get("website_url") or record.get("url") or "")
                if key:
                    stats.successful_websites.add(key)
                _persist_website_result(job, record, stats)

        failed = terminal_state not in {"completed", "complete"}
        if terminal_state in {"failed", "cancelled", "canceled"}:
            execution.error_details = "Business Discovery reported that the remote job did not complete successfully."
        _save_stats(execution, stats, remote, terminal_state, failed=failed)
        return job.contacts.count()
    except BusinessDiscoveryError as exc:
        logger.warning("Business Discovery web lane failed for job %s: %s", job.pk, str(exc))
        _save_stats(execution, stats, remote, terminal_state or "error", failed=True)
        if exc.rate_limited:
            execution.status = SourceExecution.Status.RATE_LIMITED
        execution.error_type = "rate_limit" if exc.rate_limited else "business_discovery_error"
        execution.error_details = str(exc)[:2000]
        execution.save(update_fields=["status", "error_type", "error_details"])
        return job.contacts.count()
    except Exception as exc:
        logger.exception("Unexpected Business Discovery failure for job %s", job.pk)
        _save_stats(execution, stats, remote, terminal_state or "error", failed=True)
        execution.error_type = "business_discovery_error"
        execution.error_details = f"Business Discovery stopped after an internal error ({type(exc).__name__})."
        execution.save(update_fields=["error_type", "error_details"])
        return job.contacts.count()
