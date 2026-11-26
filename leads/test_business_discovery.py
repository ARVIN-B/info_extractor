import json
import threading
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase, override_settings

from .business_discovery import _request_body, iter_sse_events, run_business_discovery_lane
from .models import JobContact, SearchJob, SourceExecution
from .web_search import run_web_lane


def make_discovery_job(*, scope=SearchJob.ScopeType.CITY, requested=5, status=SearchJob.Status.RUNNING):
    user = get_user_model().objects.create_user(
        username=f"discovery-{threading.get_ident()}-{SearchJob.objects.count()}"
    )
    return SearchJob.objects.create(
        owner=user,
        trade_name="فروشگاه موبایل",
        geographic_scope_type=scope,
        geographic_scope_name="اصفهان" if scope != SearchJob.ScopeType.IRAN else "",
        selected_sources=["neshan", "balad", "emalls", "web"],
        requested_phone_count=requested,
        max_results=requested,
        status=status,
    )


def create_payload():
    return {
        "job_id": "remote-123",
        "events_url": "/v1/jobs/remote-123/events",
        "status_url": "/v1/jobs/remote-123",
        "result_url": "/v1/jobs/remote-123/result",
    }


def sse_event(event, data, event_id=None):
    fields = []
    if event_id is not None:
        fields.append(f"id: {event_id}")
    fields += [f"event: {event}", f"data: {json.dumps(data, ensure_ascii=False)}", "", ""]
    return "\n".join(fields).encode()


class BusinessDiscoveryParserTests(TestCase):
    def test_parser_handles_comments_multiline_data_persistent_ids_and_blank_events(self):
        parsed = list(iter_sse_events([
            ": heartbeat",
            "id: 8",
            "event: progress",
            "data: {\"step\":",
            "data: 2}",
            "",
            "data: done",
            "",
        ]))
        self.assertEqual([(event.event, event.data, event.event_id) for event in parsed], [
            ("progress", '{"step\":\n2}', "8"),
            ("message", "done", "8"),
        ])

    def test_scope_mapping_and_remote_site_count_clamp(self):
        city = make_discovery_job(requested=150)
        province = make_discovery_job(scope=SearchJob.ScopeType.PROVINCE, requested=0)
        nationwide = make_discovery_job(scope=SearchJob.ScopeType.IRAN)
        self.assertEqual(_request_body(city), {"keyword": "فروشگاه موبایل", "province": "اصفهان", "count": 100})
        self.assertEqual(_request_body(province)["province"], "اصفهان")
        self.assertEqual(_request_body(province)["count"], 1)
        self.assertEqual(_request_body(nationwide)["province"], "ایران")


class BusinessDiscoveryLaneTests(TestCase):
    def setUp(self):
        self.job = make_discovery_job()
        self.execution = SourceExecution.objects.create(search_job=self.job, source_name="web")

    def _handler(self, event_stream, final=None, *, check_create=None, stream_requests=None):
        def handler(request):
            if request.url.path == "/v1/discover":
                if check_create:
                    check_create(request)
                return httpx.Response(202, json=create_payload())
            if request.url.path.endswith("/events"):
                if stream_requests is not None:
                    stream_requests.append(request)
                return event_stream(request) if callable(event_stream) else event_stream
            if request.url.path.endswith("/result"):
                return httpx.Response(200, json=final or {"websites": []})
            if request.url.path == "/v1/jobs/remote-123":
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(404)
        return httpx.MockTransport(handler)

    @override_settings(
        BUSINESS_DISCOVERY_ENABLED=True,
        BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
        BUSINESS_DISCOVERY_API_KEY="fixture-secret",
        BUSINESS_DISCOVERY_MAX_RECONNECTS=2,
    )
    def test_auth_payload_incremental_multiple_phones_local_cap_and_final_dedup(self):
        self.job.requested_phone_count = 2
        self.job.save(update_fields=["requested_phone_count"])
        checks = []
        data = {
            "website_url": "https://mobile-shop.example/",
            "status": "completed",
            "result": {
                "website_url": "https://mobile-shop.example/",
                "mobile_numbers": [
                    {"number": "09123456789", "source_url": "https://mobile-shop.example/contact"},
                    {"number": "+989123456780", "source_url": "https://mobile-shop.example/contact"},
                ],
            },
        }
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            sse_event("website_completed", data, "1") +
            sse_event("website_completed", {"website_url": data["website_url"], "result": {
                "website_url": data["website_url"],
                "mobile_numbers": ["09123456789", "09123456781"],
            }}, "2") +
            sse_event("job_completed", {"status": "completed"}, "3")
        ))
        final = {"websites": [{"website_url": data["website_url"], "mobile_numbers": [
            {"number": "09123456789", "source_url": "https://mobile-shop.example/contact"},
        ]}]}

        def verify_create(request):
            checks.append((request.headers.get("Authorization"), json.loads(request.content)))

        with override_settings(BUSINESS_DISCOVERY_API_KEY="fixture-secret"):
            with patch("httpx.Client", return_value=httpx.Client(transport=self._handler(stream, final, check_create=verify_create))) as client_factory:
                run_business_discovery_lane(self.job, self.execution)
        self.assertEqual(checks, [("Bearer fixture-secret", {"keyword": "فروشگاه موبایل", "province": "اصفهان", "count": 2})])
        self.assertEqual(self.job.contacts.count(), 2)
        self.assertEqual(set(self.job.contacts.values_list("normalized_number", flat=True)), {"09123456789", "09123456780"})
        contact = self.job.contacts.get(normalized_number="09123456789")
        self.assertEqual(contact.website, "https://mobile-shop.example")
        self.assertEqual(contact.evidence_url, "https://mobile-shop.example/contact")
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertEqual(self.execution.result_count, 1)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["contacts_created"], 2)
        self.assertEqual(self.execution.checkpoint["business_discovery"]["job_id"], "remote-123")

    @override_settings(
        BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
        BUSINESS_DISCOVERY_API_KEY="fixture-secret",
        BUSINESS_DISCOVERY_MAX_RECONNECTS=2,
    )
    def test_persists_contact_before_stream_continues_to_terminal_event(self):
        job = self.job
        expected = "09123456789"

        class ObserveIncrementalPersistence(httpx.SyncByteStream):
            def __init__(self):
                self.persisted_before_terminal = False

            def __iter__(self):
                yield sse_event("website_completed", {
                    "website_url": "https://shop.example",
                    "result": {"mobile_numbers": [expected]},
                }, "1")
                self.persisted_before_terminal = JobContact.objects.filter(
                    search_job=job, normalized_number=expected,
                ).exists()
                yield sse_event("job_completed", {}, "2")

        body = ObserveIncrementalPersistence()
        response = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
        client = httpx.Client(transport=self._handler(response))
        with patch("httpx.Client", return_value=client):
            run_business_discovery_lane(job, self.execution)
        self.assertTrue(body.persisted_before_terminal)
        self.assertTrue(JobContact.objects.filter(search_job=job, normalized_number=expected).exists())

    @override_settings(
        BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
        BUSINESS_DISCOVERY_API_KEY="fixture-secret",
        BUSINESS_DISCOVERY_MAX_RECONNECTS=2,
    )
    def test_reconnect_sends_last_event_id_and_final_result_recovers_missing_contact(self):
        requests = []
        first_stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_DisconnectAfterProgress())
        second_stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            sse_event("website_completed", {"website_url": "https://found.example", "result": {
                "website_url": "https://found.example", "mobile_numbers": ["09123456789"],
            }}, "11") + sse_event("job_completed", {}, "12")
        ))
        streams = iter([first_stream, second_stream])
        final = {"websites": [{"website_url": "https://reconciled.example", "mobile_numbers": [
            {"number": "09123456780", "source_url": "https://reconciled.example/contact"},
        ]}]}
        transport = self._handler(lambda request: next(streams), final, stream_requests=requests)
        # Keep endpoint routing and canned streaming responses distinct.
        def handler(request):
            if request.url.path == "/v1/discover":
                return httpx.Response(202, json=create_payload())
            if request.url.path.endswith("/events"):
                requests.append(request)
                return next(streams)
            if request.url.path == "/v1/jobs/remote-123":
                return httpx.Response(200, json={"status": "running"})
            if request.url.path.endswith("/result"):
                return httpx.Response(200, json=final)
            return httpx.Response(404)
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch("httpx.Client", return_value=client):
            run_business_discovery_lane(self.job, self.execution)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].headers.get("Last-Event-ID"), "10")
        self.assertEqual(self.job.contacts.count(), 2)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.diagnostics["business_discovery"]["reconnect_count"], 1)
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)

    @override_settings(
        BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
        BUSINESS_DISCOVERY_API_KEY="fixture-secret",
        BUSINESS_DISCOVERY_MAX_RECONNECTS=1,
    )
    def test_website_completed_without_result_is_valid_and_malformed_events_are_counted(self):
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            b"event: website_completed\ndata: {\"website_url\": \"https://empty.example\", \"status\": \"completed\"}\n\n"
            b"event: progress\ndata: {not-json}\n\n"
            + sse_event("job_completed", {}, "3")
        ))
        client = httpx.Client(transport=self._handler(stream))
        with patch("httpx.Client", return_value=client):
            run_business_discovery_lane(self.job, self.execution)
        self.assertEqual(self.job.contacts.count(), 0)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.result_count, 1)
        self.assertEqual(self.execution.status, SourceExecution.Status.PARTIAL)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["malformed_event_count"], 1)

    @override_settings(
        BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
        BUSINESS_DISCOVERY_API_KEY="fixture-secret",
        BUSINESS_DISCOVERY_MAX_RECONNECTS=2,
    )
    def test_worker_resume_reuses_checkpointed_remote_job_and_counters(self):
        self.execution.checkpoint = {"business_discovery": {
            "job_id": "remote-123",
            "events": "http://discovery.test/v1/jobs/remote-123/events",
            "status": "http://discovery.test/v1/jobs/remote-123",
            "result": "http://discovery.test/v1/jobs/remote-123/result",
            "last_event_id": "9",
            "progress": {"event_count": 4, "reconnect_count": 1, "successful_websites": []},
        }}
        self.execution.save(update_fields=["checkpoint"])
        requests = []
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_event("job_completed", {}, "10"))
        client = httpx.Client(transport=self._handler(stream, stream_requests=requests))
        with patch("httpx.Client", return_value=client):
            run_business_discovery_lane(self.job, self.execution)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].headers.get("Last-Event-ID"), "9")
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.diagnostics["business_discovery"]["event_count"], 5)
        self.assertEqual(self.execution.diagnostics["business_discovery"]["reconnect_count"], 1)

    @override_settings(BUSINESS_DISCOVERY_BASE_URL="http://discovery.test", BUSINESS_DISCOVERY_API_KEY="secret")
    def test_authentication_errors_are_sanitized_and_only_fail_web_execution(self):
        client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403, json={"detail": "no"})))
        with patch("httpx.Client", return_value=client):
            result = run_business_discovery_lane(self.job, self.execution)
        self.assertEqual(result, 0)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.FAILED)
        self.assertIn("HTTP 403", self.execution.error_details)
        self.assertNotIn("secret", self.execution.error_details)

    @override_settings(BUSINESS_DISCOVERY_BASE_URL="http://discovery.test", BUSINESS_DISCOVERY_API_KEY="fixture-secret")
    def test_connection_failure_is_reported_without_credentials(self):
        def fail(request):
            raise httpx.ConnectError("network unreachable", request=request)
        client = httpx.Client(transport=httpx.MockTransport(fail))
        with patch("httpx.Client", return_value=client):
            run_business_discovery_lane(self.job, self.execution)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.FAILED)
        self.assertIn("ConnectError", self.execution.error_details)
        self.assertNotIn("fixture-secret", self.execution.error_details)

    @override_settings(BUSINESS_DISCOVERY_BASE_URL="http://discovery.test", BUSINESS_DISCOVERY_API_KEY="fixture-secret")
    def test_rate_limit_and_server_errors_have_sanitized_statuses(self):
        for status, expected in ((401, SourceExecution.Status.FAILED), (429, SourceExecution.Status.RATE_LIMITED), (503, SourceExecution.Status.FAILED)):
            with self.subTest(status=status):
                self.execution.status = SourceExecution.Status.QUEUED
                self.execution.save(update_fields=["status"])
                client = httpx.Client(transport=httpx.MockTransport(lambda request, status=status: httpx.Response(status, json={"detail": "ignored"})))
                with patch("httpx.Client", return_value=client):
                    run_business_discovery_lane(self.job, self.execution)
                self.execution.refresh_from_db()
                self.assertEqual(self.execution.status, expected)
                self.assertIn(str(status), self.execution.error_details)
                self.assertNotIn("fixture-secret", self.execution.error_details)

    @override_settings(BUSINESS_DISCOVERY_ENABLED=False)
    def test_disabled_remote_provider_uses_existing_local_web_fallback(self):
        with patch("leads.web_search._run_local_web_lane", return_value=7) as local_lane:
            self.assertEqual(run_web_lane(self.job, self.execution), 7)
        local_lane.assert_called_once_with(self.job, self.execution)


class _DisconnectAfterProgress(httpx.SyncByteStream):
    def __iter__(self):
        yield b"id: 10\nevent: progress\ndata: {\"step\": 1}\n\n"
        raise httpx.ReadError("simulated connection reset")


class BusinessDiscoveryIsolationTests(TransactionTestCase):
    @override_settings(BUSINESS_DISCOVERY_ENABLED=True, BUSINESS_DISCOVERY_API_KEY="")
    def test_remote_failure_does_not_stop_the_three_mcp_lanes(self):
        job = make_discovery_job()
        other_sources = [
            SourceExecution.objects.create(
                search_job=job, source_name=source, status=SourceExecution.Status.COMPLETED,
            )
            for source in ("neshan", "balad", "emalls")
        ]
        execution = SourceExecution.objects.create(search_job=job, source_name="web")
        run_business_discovery_lane(job, execution)
        self.assertEqual([item.status for item in other_sources], [SourceExecution.Status.COMPLETED] * 3)
        execution.refresh_from_db()
        self.assertEqual(execution.status, SourceExecution.Status.FAILED)
