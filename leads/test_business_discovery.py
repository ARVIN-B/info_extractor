import hashlib
import json
import threading
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import TestCase, override_settings

from .business_discovery import (
    LaneStats,
    _create_remote_job,
    _records_from_result,
    _remote_diagnostics,
    _request_body,
    _attempt_remote_stop,
    iter_sse_events,
    run_business_discovery_lane,
)
from .models import JobContact, SearchJob, SourceExecution


def make_job(requested=3):
    user = get_user_model().objects.create_user(
        username=f"bd-v3-{threading.get_ident()}-{SearchJob.objects.count()}"
    )
    return SearchJob.objects.create(
        owner=user,
        trade_name="mobile",
        geographic_scope_type=SearchJob.ScopeType.CITY,
        geographic_scope_name="Isfahan",
        selected_sources=["neshan", "balad", "emalls", "web"],
        requested_phone_count=requested,
        max_results=requested,
        status=SearchJob.Status.RUNNING,
    )


def event(name, data, event_id):
    return f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data)}\n\n".encode()


def created(schema_version=3):
    return {
        "schema_version": schema_version,
        "job_id": "remote-1",
        "events_url": "/v1/jobs/remote-1/events",
        "status_url": "/v1/jobs/remote-1",
        "result_url": "/v1/jobs/remote-1/result",
        "stop_url": "/v1/jobs/remote-1/stop",
    }


def record(number, **overrides):
    return {
        "number": number,
        "source_url": "https://shop.example/contact",
        "website_url": "https://shop.example/",
        "page_title": "Example Business",
        "page_description": "Description from the page",
        **overrides,
    }


def found(number, event_id, **overrides):
    return event("number_found", {"result": record(number, **overrides), "candidate_url": "https://shop.example/contact"}, event_id)


@override_settings(
    BUSINESS_DISCOVERY_ENABLED=True,
    BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
    BUSINESS_DISCOVERY_API_KEY="test-key",
)
class BusinessDiscoveryV3Tests(TestCase):
    def setUp(self):
        self.job = make_job()
        self.execution = SourceExecution.objects.create(search_job=self.job, source_name="web")
        self.requests = []

    def mock_client(self, event_responses, final=None, status_responses=None, stop_responses=None, schema_version=3):
        event_responses = list(event_responses)
        status_responses = list(status_responses or [])
        stop_responses = list(stop_responses or [])

        def handler(request):
            self.requests.append(request)
            path = request.url.path
            if path == "/v1/discover":
                return httpx.Response(202, json=created(schema_version))
            if path.endswith("/events"):
                response = event_responses.pop(0) if len(event_responses) > 1 else (event_responses[0] if event_responses else b"")
                if isinstance(response, httpx.Response):
                    return response
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=response)
            if path.endswith("/stop"):
                response = stop_responses.pop(0) if len(stop_responses) > 1 else (stop_responses[0] if stop_responses else None)
                return response or httpx.Response(202, json={"status": "running", "stop_requested": True})
            if path.endswith("/result"):
                return httpx.Response(200, json=final or {"status": "completed", "results": []})
            if path.endswith("/remote-1"):
                response = status_responses.pop(0) if len(status_responses) > 1 else (status_responses[0] if status_responses else {"status": "running"})
                if isinstance(response, httpx.Response):
                    return response
                return httpx.Response(200, json=response)
            if "/decisions/" in path:
                return httpx.Response(200, json={"accepted": True})
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(handler))

    def run_lane(self, client):
        with patch("httpx.Client", return_value=client):
            return run_business_discovery_lane(self.job, self.execution)

    def seed_remote(self, *, schema_version=3, last_event_id="", pending_decision=None, progress=None):
        payload = created(schema_version)
        remote = {
            "schema_version": schema_version,
            "job_id": payload["job_id"],
            "events": "http://discovery.test" + payload["events_url"],
            "status": "http://discovery.test" + payload["status_url"],
            "result": "http://discovery.test" + payload["result_url"],
            "stop": "http://discovery.test" + payload["stop_url"],
            "last_event_id": last_event_id,
            "progress": progress or {},
        }
        if pending_decision:
            remote["pending_decision"] = pending_decision
        self.execution.checkpoint = {"business_discovery": remote}
        self.execution.save(update_fields=["checkpoint"])
        return remote

    def test_api_v3_is_accepted_and_creation_keeps_count_null(self):
        client = self.mock_client([event("job_completed", {"reason": "search_exhausted"}, "1")])
        self.run_lane(client)
        request = next(item for item in self.requests if item.url.path == "/v1/discover")
        self.assertEqual(json.loads(request.content), {"keyword": "mobile", "province": "Isfahan", "count": None})
        self.assertEqual(request.headers["Authorization"], "Bearer test-key")
        self.assertEqual(_request_body(self.job)["count"], None)

    def test_idempotency_key_is_stable_for_retries_of_same_local_job(self):
        client = self.mock_client([event("job_completed", {}, "1")])
        from .business_discovery import LaneStats
        from .business_discovery import _base_url
        headers = {"Authorization": "Bearer test-key"}
        _create_remote_job(client, self.job, _base_url(), headers, LaneStats())
        _create_remote_job(client, self.job, _base_url(), headers, LaneStats())
        requests = [item for item in self.requests if item.url.path == "/v1/discover"]
        self.assertEqual(requests[0].headers["Idempotency-Key"], requests[1].headers["Idempotency-Key"])
        self.assertEqual(requests[0].headers["Idempotency-Key"], hashlib.sha256(f"info-extractor:{self.job.pk}".encode()).hexdigest())

    def test_number_found_reads_nested_result_and_persists_fields_immediately(self):
        client = self.mock_client([found("09123456789", "1") + event("job_completed", {}, "2")])
        self.run_lane(client)
        contact = JobContact.objects.get(search_job=self.job)
        self.assertEqual(contact.website, "https://shop.example")
        self.assertEqual(contact.evidence_url, "https://shop.example/contact")
        self.assertEqual(contact.business_name, "Example Business")
        self.assertEqual(contact.description, "Description from the page")
        self.assertEqual(contact.source_name, "web")

    def test_number_found_is_saved_without_waiting_for_url_completed(self):
        client = self.mock_client([found("09123456789", "1") + event("job_completed", {}, "2")])
        self.run_lane(client)
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertEqual(self.execution.refresh_from_db() or self.execution.diagnostics["business_discovery"]["records_received"], 1)

    def test_duplicate_number_found_events_are_idempotent(self):
        stream = found("09123456789", "1") + found("09123456789", "2") + event("job_completed", {}, "3")
        self.run_lane(self.mock_client([stream]))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["records_received"], 1)

    def test_url_completed_does_not_send_approval_for_v3(self):
        aggregate = {"candidate_url": "https://shop.example/contact", "results": [record("09123456789")], "error": None}
        stream = event("url_completed", aggregate, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream]))
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)

    def test_empty_url_completed_needs_no_legacy_decision_fields(self):
        stream = event("url_completed", {"results": [], "error": None}, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream]))
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_url_completed_with_crawl_error_is_nonterminal_and_needs_no_decision(self):
        stream = event("url_completed", {"results": [], "error": "crawl timeout"}, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream]))
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_schema_four_url_completion_also_never_uses_decision_endpoint(self):
        stream = event("url_completed", {"results": [], "error": None}, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream], schema_version=4))
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_target_reached_by_number_found_calls_dedicated_stop_endpoint(self):
        self.job.requested_phone_count = 1
        self.job.save(update_fields=["requested_phone_count"])
        stream = found("09123456789", "1") + event("job_stopped", {"reason": "stop_requested"}, "2")
        self.run_lane(self.mock_client([stream], final={"status": "stopped", "results": [record("09123456789")]}))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertTrue(any(item.method == "POST" and item.url.path.endswith("/stop") for item in self.requests))
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_stop_202_is_only_acknowledgment_and_queued_is_nonterminal(self):
        self.job.requested_phone_count = 1
        self.job.save(update_fields=["requested_phone_count"])
        streams = [
            found("09123456789", "1"),
            event("job_stopped", {"reason": "stop_requested"}, "2"),
        ]
        client = self.mock_client(
            streams,
            final={"status": "stopped", "reason": "stop_requested", "results": [record("09123456789")]},
            status_responses=[{"status": "queued"}],
        )
        self.run_lane(client)
        event_requests = [item for item in self.requests if item.url.path.endswith("/events")]
        self.assertEqual(len(event_requests), 2)
        self.assertEqual(self.execution.status, SourceExecution.Status.STOPPED)
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertTrue(self.execution.checkpoint["business_discovery"]["stop_requested"])

    def test_stop_retry_uses_its_own_backoff_counter_and_retry_after(self):
        self.seed_remote()
        client = self.mock_client(
            [], stop_responses=[
                httpx.Response(429, headers={"Retry-After": "7"}, json={"detail": "busy"}),
                httpx.Response(202, json={"status": "running", "stop_requested": True}),
            ],
        )
        remote = self.execution.checkpoint["business_discovery"]
        stats = LaneStats()
        first_delay = _attempt_remote_stop(client, self.execution, remote, {"Authorization": "Bearer test-key"}, stats, self.job.pk)
        self.assertEqual(first_delay, 7)
        self.assertEqual(stats.reconnect_count, 0)
        self.assertEqual(remote["stop_attempts"], 1)
        self.assertFalse(remote.get("stop_requested", False))
        deferred_delay = _attempt_remote_stop(client, self.execution, remote, {"Authorization": "Bearer test-key"}, stats, self.job.pk)
        self.assertGreater(deferred_delay, 0)
        self.assertEqual(remote["stop_attempts"], 1)
        remote["stop_retry_after"] = 0
        second_delay = _attempt_remote_stop(client, self.execution, remote, {"Authorization": "Bearer test-key"}, stats, self.job.pk)
        self.assertIsNone(second_delay)
        self.assertTrue(remote["stop_requested"])
        self.assertEqual(remote["stop_attempts"], 2)

    def test_sse_429_and_5xx_retries_without_fixed_reconnect_ceiling(self):
        stream = event("job_completed", {"reason": "search_exhausted"}, "1")
        client = self.mock_client([
            httpx.Response(429, headers={"Retry-After": "3"}, json={"detail": "slow down"}),
            httpx.Response(503, headers={"Retry-After": "5"}, json={"detail": "temporarily unavailable"}),
            stream,
        ])
        with patch("leads.business_discovery.time.sleep") as sleep:
            self.run_lane(client)
        event_requests = [item for item in self.requests if item.url.path.endswith("/events")]
        self.assertEqual(len(event_requests), 3)
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        sleep.assert_any_call(3)
        sleep.assert_any_call(5)

    def test_sse_heartbeat_and_queued_status_are_not_terminal(self):
        client = self.mock_client(
            [b": heartbeat\n\n", event("job_completed", {"reason": "search_exhausted"}, "1")],
            status_responses=[{"status": "queued"}],
        )
        self.run_lane(client)
        event_requests = [item for item in self.requests if item.url.path.endswith("/events")]
        self.assertEqual(len(event_requests), 2)
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)

    def test_explicit_local_cancellation_calls_stop_endpoint(self):
        stream = event("job_stopped", {"reason": "stop_requested"}, "1")
        client = self.mock_client([stream], final={"status": "stopped", "results": []})
        with patch("leads.business_discovery._is_locally_cancelled", return_value=True):
            self.run_lane(client)
        self.assertTrue(any(item.method == "POST" and item.url.path.endswith("/stop") for item in self.requests))
        self.assertEqual(self.execution.status, SourceExecution.Status.CANCELLED)

    def test_global_target_is_never_exceeded_when_other_lane_has_contacts(self):
        self.job.requested_phone_count = 2
        self.job.save(update_fields=["requested_phone_count"])
        JobContact.objects.create(search_job=self.job, normalized_number="09111111111", source_name="neshan")
        stream = found("09122222222", "1") + found("09133333333", "2") + event("job_stopped", {}, "3")
        self.run_lane(self.mock_client([stream], final={"status": "stopped", "results": []}))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 2)

    def test_final_result_reconciliation_adds_missing_records_without_duplicates(self):
        self.job.requested_phone_count = 2
        self.job.save(update_fields=["requested_phone_count"])
        first = record("09111111111")
        second = record("09122222222", source_url="https://shop.example/about")
        stream = event("number_found", {"result": first}, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream], final={"status": "completed", "results": [first, second]}))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 2)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["records_received"], 2)

    def test_reconnect_uses_last_committed_event_id_and_deduplicates_replay(self):
        self.job.requested_phone_count = 2
        self.job.save(update_fields=["requested_phone_count"])
        replay = found("09111111111", "1")
        first_stream = replay
        second_stream = replay + found("09122222222", "2") + event("job_completed", {}, "3")
        self.run_lane(self.mock_client([first_stream, second_stream]))
        event_requests = [item for item in self.requests if item.url.path.endswith("/events")]
        self.assertEqual(event_requests[1].headers.get("Last-Event-ID"), "1")
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 2)

    def test_replayed_number_url_aggregate_and_final_result_are_idempotent(self):
        row = record("09123456789")
        stream = event("number_found", {"result": row}, "1") + event(
            "url_completed", {"results": [row]}, "2"
        ) + event("job_completed", {}, "3")
        self.run_lane(self.mock_client([stream], final={"status": "completed", "results": [row]}))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["records_received"], 1)

    def test_pending_true_checkpoint_is_cleared_without_decision_post(self):
        self.seed_remote(schema_version=4, last_event_id="8", pending_decision={
            "value": True, "event_id": "9", "decision_id": "old-true", "decision_url": "http://discovery.test/decide",
        })
        self.run_lane(self.mock_client([event("job_completed", {}, "10")], schema_version=3))
        self.execution.refresh_from_db()
        remote = self.execution.checkpoint["business_discovery"]
        self.assertNotIn("pending_decision", remote)
        self.assertEqual(remote["last_event_id"], "10")
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_pending_false_checkpoint_is_translated_to_stop_before_cursor_commit(self):
        self.job.requested_phone_count = 2
        self.job.save(update_fields=["requested_phone_count"])
        self.seed_remote(schema_version=4, last_event_id="8", pending_decision={
            "value": False, "event_id": "9", "decision_id": "old-false", "decision_url": "http://discovery.test/decide",
        })
        self.run_lane(self.mock_client([event("job_stopped", {"reason": "stop_requested"}, "10")],
                                       final={"status": "stopped", "results": []}))
        self.execution.refresh_from_db()
        remote = self.execution.checkpoint["business_discovery"]
        self.assertNotIn("pending_decision", remote)
        self.assertTrue(remote["stop_requested"])
        stop_index = next(i for i, item in enumerate(self.requests) if item.url.path.endswith("/stop"))
        event_index = next(i for i, item in enumerate(self.requests) if item.url.path.endswith("/events"))
        self.assertLess(stop_index, event_index)
        self.assertFalse(any("/decisions/" in item.url.path for item in self.requests))

    def test_paused_memory_phase_is_not_a_terminal_state(self):
        first_stream = event("search_progress", {"current_stage": "paused_memory", "current_phase": "search"}, "1")
        second_stream = event("job_completed", {"reason": "search_exhausted"}, "2")
        client = self.mock_client([first_stream, second_stream], status_responses=[
            {"status": "running", "current_stage": "paused_memory", "memory_pause": {"reason": "low memory"}},
        ])
        self.run_lane(client)
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["latest_status"]["current_stage"], "paused_memory")

    def test_search_exhaustion_is_a_normal_completed_job_with_diagnostics(self):
        terminal = {"reason": "search_exhausted", "search_diagnostics": {"query_count": 4, "queries_attempted": 4, "pages": 7, "raw_results": 20, "valid_urls": 0}}
        final = {"status": "completed", "reason": "search_exhausted", "discovered_page_count": 0,
                 "processed_page_count": 0, "search_diagnostics": terminal["search_diagnostics"], "results": []}
        self.run_lane(self.mock_client([event("job_completed", terminal, "1")], final=final))
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["final"]["search_diagnostics"]["pages"], 7)
        self.assertIn("queries: 4", self.execution.error_details)

    def test_remote_failure_keeps_immediately_persisted_results_and_diagnostics(self):
        terminal = {"reason": "crawl_error", "errors": [{"stage": "crawl", "message": "failed"}]}
        stream = found("09123456789", "1") + event("job_failed", terminal, "2")
        self.run_lane(self.mock_client([stream], final={"status": "failed", "results": [record("09123456789")], "errors": terminal["errors"]}))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
        self.assertEqual(self.execution.status, SourceExecution.Status.PARTIAL)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["terminal_event"]["reason"], "crawl_error")

    def test_remote_diagnostics_are_bounded_and_exclude_result_payloads(self):
        data = {
            "current_stage": "paused_memory", "current_phase": "search", "current_query": "category city",
            "batch_url_count": 12, "retry_at": 123.0,
            "memory_pause": {"reason": "low", "snapshot": {"host_available_mb": 100, "secret": "x"}},
            "search_diagnostics": {"pages": 9, "raw_results": 99, "private": "x"},
            "results": [record("09123456789")], "authorization": "Bearer secret",
        }
        safe = _remote_diagnostics(data)
        self.assertEqual(safe["current_stage"], "paused_memory")
        self.assertEqual(safe["search_diagnostics"], {"pages": 9, "raw_results": 99})
        self.assertNotIn("results", safe)
        self.assertNotIn("authorization", safe)
        self.assertNotIn("secret", safe["memory_pause"]["snapshot"])

    def test_records_parser_reads_api_v3_top_level_results(self):
        rows = [record("09123456789")]
        self.assertEqual(_records_from_result({"schema_version": 3, "status": "completed", "results": rows}), rows)
        self.assertEqual(_records_from_result({"websites": [{"number": "09123456789"}]}), [])
        parsed = list(iter_sse_events(["id: 7", "event: number_found", 'data: {"result":{}}', ""]))
        self.assertEqual(parsed[0].event_id, "7")
        self.assertEqual(parsed[0].event, "number_found")

    def test_invalid_mobile_from_number_found_is_rejected(self):
        stream = event("number_found", {"result": record("02112345678")}, "1") + event("job_completed", {}, "2")
        self.run_lane(self.mock_client([stream]))
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 0)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["records_received"], 0)

    def test_database_persistence_error_replays_event_without_advancing_cursor(self):
        stream1 = found("09123456789", "1")
        stream2 = stream1 + event("job_completed", {}, "2")
        client = self.mock_client([stream1, stream2])
        from . import business_discovery
        real_persist = business_discovery.persist_job_contact
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError("database is locked")
            return real_persist(*args, **kwargs)

        with patch("httpx.Client", return_value=client), patch("leads.business_discovery.persist_job_contact", side_effect=flaky), patch("leads.business_discovery.time.sleep"):
            run_business_discovery_lane(self.job, self.execution)
        event_requests = [item for item in self.requests if item.url.path.endswith("/events")]
        self.assertNotIn("Last-Event-ID", event_requests[1].headers)
        self.assertEqual(JobContact.objects.filter(search_job=self.job).count(), 1)
