import json
import threading
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from concurrent.futures import Future
from django.test import TestCase, override_settings

from .business_discovery import _records_from_result, _request_body, iter_sse_events, run_business_discovery_lane
from .models import JobContact, SearchJob, SourceExecution


def make_job(*, requested=1):
    user = get_user_model().objects.create_user(username=f"bd-v2-{threading.get_ident()}-{SearchJob.objects.count()}")
    return SearchJob.objects.create(
        owner=user, trade_name="الکترونیکی", geographic_scope_type=SearchJob.ScopeType.CITY,
        geographic_scope_name="اصفهان", selected_sources=["neshan", "balad", "emalls", "web"],
        requested_phone_count=requested, max_results=requested, status=SearchJob.Status.RUNNING,
    )


def event(name, data, event_id):
    return f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def create_response():
    return {
        "schema_version": 2, "job_id": "remote-1",
        "events_url": "/v1/jobs/remote-1/events", "status_url": "/v1/jobs/remote-1",
        "result_url": "/v1/jobs/remote-1/result", "stop_url": "/v1/jobs/remote-1/stop",
    }


def record(number, source_url="https://shop.example/contact"):
    return {"number": number, "source_url": source_url, "website_url": "https://shop.example/",
            "page_title": "فروشگاه نمونه", "page_description": "توضیحات کوتاه"}


@override_settings(BUSINESS_DISCOVERY_ENABLED=True, BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
                  BUSINESS_DISCOVERY_API_KEY="test-key", BUSINESS_DISCOVERY_MAX_RECONNECTS=2)
class BusinessDiscoveryV2Tests(TestCase):
    def setUp(self):
        self.job = make_job(requested=1)
        self.execution = SourceExecution.objects.create(search_job=self.job, source_name="web")

    def transport(self, stream, *, requests=None, final=None):
        def handler(request):
            if request.url.path == "/v1/discover":
                if requests is not None:
                    requests.append(request)
                return httpx.Response(202, json=create_response())
            if request.url.path.endswith("/events"):
                if requests is not None:
                    requests.append(request)
                return stream
            if request.url.path.endswith("/stop"):
                if requests is not None:
                    requests.append(request)
                return httpx.Response(202, json={"status": "stopping"})
            if request.url.path.endswith("/result"):
                return httpx.Response(200, json=final or {"status": "stopped", "results": []})
            if request.url.path == "/v1/jobs/remote-1":
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(404)
        return httpx.MockTransport(handler)

    def run_lane(self, client):
        with patch("httpx.Client", return_value=client):
            return run_business_discovery_lane(self.job, self.execution)

    def test_api_v2_uses_null_count_and_idempotency_key(self):
        requests = []
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=event("job_completed", {}, "1"))
        client = httpx.Client(transport=self.transport(stream, requests=requests))
        self.run_lane(client)
        create = requests[0]
        self.assertEqual(json.loads(create.content), {"keyword": "الکترونیکی", "province": "اصفهان", "count": None})
        self.assertTrue(create.headers.get("Idempotency-Key"))
        self.assertEqual(_request_body(self.job)["count"], None)

    def test_url_batch_is_flat_deduplicated_and_not_truncated_when_target_overshoots(self):
        rows = [record("09123456789"), record("+989123456780", "https://shop.example/about")]
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            event("url_results_found", {"url": "https://shop.example/contact", "results": rows}, "1")
            + event("job_stopped", {"status": "stopped"}, "2")
        ))
        client = httpx.Client(transport=self.transport(stream, final={"status": "stopped", "results": rows}))
        self.run_lane(client)
        self.assertEqual(set(self.job.contacts.values_list("normalized_number", flat=True)), {"09123456789", "09123456780"})
        contact = self.job.contacts.get(normalized_number="09123456789")
        self.assertEqual(contact.website, "https://shop.example")
        self.assertEqual(contact.evidence_url, "https://shop.example/contact")
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.STOPPED)

    def test_global_target_calls_remote_stop_and_consumes_terminal_event(self):
        requests = []
        rows = [record("09123456789"), record("09123456780")]
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            event("url_results_found", {"results": rows}, "4") + event("job_stopped", {}, "5")
        ))
        client = httpx.Client(transport=self.transport(stream, requests=requests, final={"status": "stopped", "results": rows}))
        self.run_lane(client)
        stop_requests = [req for req in requests if req.url.path.endswith("/stop")]
        self.assertEqual(len(stop_requests), 1)
        self.assertEqual(stop_requests[0].headers.get("Authorization"), "Bearer test-key")
        self.assertEqual(self.job.contacts.count(), 2)

    def test_manual_cancel_requests_remote_stop_and_keeps_active_url_results(self):
        requests = []
        job = self.job

        class CancelBetweenEvents(httpx.SyncByteStream):
            def __iter__(self):
                yield event("url_results_found", {"results": [record("09123456789")]}, "1")
                SearchJob.objects.filter(pk=job.pk).update(status=SearchJob.Status.CANCELLED)
                yield event("job_stopped", {"status": "stopped"}, "2")

        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=CancelBetweenEvents())
        client = httpx.Client(transport=self.transport(stream, requests=requests,
            final={"status": "stopped", "results": [record("09123456789")] }))
        self.run_lane(client)
        self.assertTrue(self.job.contacts.filter(normalized_number="09123456789").exists())
        self.assertEqual(len([request for request in requests if request.url.path.endswith("/stop")]), 1)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.CANCELLED)
        self.execution.refresh_from_db()
        self.assertGreaterEqual(self.execution.diagnostics["business_discovery"]["duplicates"], 1)

    def test_reconnect_uses_last_event_id_without_old_event_contract(self):
        requests = []
        first = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Disconnect())
        second = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            event("url_results_found", {"results": [record("09123456789")]}, "11")
            + event("job_completed", {}, "12")
        ))
        streams = iter([first, second])
        transport = self.transport(first, requests=requests)
        original = transport
        def handler(request):
            if request.url.path.endswith("/events"):
                requests.append(request)
                return next(streams)
            return original_handler(request)
        original_handler = original.handler
        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.run_lane(client)
        event_requests = [req for req in requests if req.url.path.endswith("/events")]
        self.assertEqual(len(event_requests), 2)
        self.assertEqual(event_requests[1].headers.get("Last-Event-ID"), "10")
        self.assertEqual(self.job.contacts.count(), 1)

    def test_result_parser_only_uses_v2_flat_results(self):
        self.assertEqual(_records_from_result({"results": [record("09123456789")]}), [record("09123456789")])
        self.assertEqual(_records_from_result({"websites": [{"mobile_numbers": ["09123456789"]}]}), [])
        parsed = list(iter_sse_events(["id: 7", "event: job_stopped", 'data: {"status":"stopped"}', ""]))
        self.assertEqual(parsed[0].event_id, "7")

    @override_settings(BUSINESS_DISCOVERY_ENABLED=True, BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
                       BUSINESS_DISCOVERY_API_KEY="test-key", BUSINESS_DISCOVERY_MAX_RECONNECTS=2)
    def test_configured_client_contract(self):
        # The override is applied for this test; the default decorator is kept local to other cases.
        rows = [record("09123456789")]
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            event("url_results_found", {"results": rows}, "1") + event("job_stopped", {}, "2")
        ))
        client = httpx.Client(transport=self.transport(stream, final={"status": "stopped", "results": rows}))
        self.run_lane(client)


class _Disconnect(httpx.SyncByteStream):
    def __iter__(self):
        yield b"id: 10\nevent: progress\ndata: {\"step\":1}\n\n"
        raise httpx.ReadError("simulated connection reset")


class SourceConcurrencyTests(TestCase):
    def test_all_four_source_lanes_are_submitted_to_one_four_worker_pool(self):
        from .tasks import run_search_job

        job = make_job(requested=10)
        job.status = SearchJob.Status.QUEUED
        job.save(update_fields=["status"])
        SourceExecution.objects.filter(search_job=job).delete()
        submitted = []

        class SubmissionPool:
            def __init__(self, max_workers, **_kwargs):
                self.max_workers = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def submit(self, function, *args):
                submitted.append((function, args, self.max_workers))
                future = Future()
                future.set_result(None)
                return future

        with patch("leads.tasks.ThreadPoolExecutor", SubmissionPool):
            result = run_search_job.run(job.pk)

        self.assertEqual(len(submitted), 4)
        self.assertEqual({args[0] for _function, args, _workers in submitted}, {"neshan", "balad", "emalls", "web"})
        self.assertEqual({workers for _function, _args, workers in submitted}, {4})
        self.assertEqual(result["status"], SearchJob.Status.COMPLETED)
