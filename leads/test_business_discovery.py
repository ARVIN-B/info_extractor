import json
import threading
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from .business_discovery import LaneStats, _deliver_pending_decision, _records_from_result, _request_body, iter_sse_events, run_business_discovery_lane
from .models import JobContact, SearchJob, SourceExecution


def make_job(requested=1):
    user = get_user_model().objects.create_user(username=f"bd-v4-{threading.get_ident()}-{SearchJob.objects.count()}")
    return SearchJob.objects.create(
        owner=user, trade_name="الکترونیکی", geographic_scope_type=SearchJob.ScopeType.CITY,
        geographic_scope_name="اصفهان", selected_sources=["neshan", "balad", "emalls", "web"],
        requested_phone_count=requested, max_results=requested, status=SearchJob.Status.RUNNING,
    )


def event(name, data, event_id):
    return f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def created():
    return {"schema_version": 4, "job_id": "remote-1", "events_url": "/v1/jobs/remote-1/events",
            "status_url": "/v1/jobs/remote-1", "result_url": "/v1/jobs/remote-1/result",
            "stop_url": "/v1/jobs/remote-1/stop"}


def record(number):
    return {"number": number, "source_url": "https://shop.example/contact", "website_url": "https://shop.example/",
            "business_name": "نمونه", "description": "توضیح"}


@override_settings(BUSINESS_DISCOVERY_ENABLED=True, BUSINESS_DISCOVERY_BASE_URL="http://discovery.test",
                   BUSINESS_DISCOVERY_API_KEY="test-key", BUSINESS_DISCOVERY_MAX_RECONNECTS=2)
class BusinessDiscoveryV4Tests(TestCase):
    def setUp(self):
        self.job = make_job(1)
        self.execution = SourceExecution.objects.create(search_job=self.job, source_name="web")
        self.requests = []

    def mock_client(self, events, final=None, *, decision_handler=None):
        def handler(request):
            self.requests.append(request)
            if request.url.path == "/v1/discover":
                return httpx.Response(202, json=created())
            if request.url.path.endswith("/events"):
                return events
            if "/decisions/" in request.url.path:
                return decision_handler(request) if decision_handler else httpx.Response(200, json={"accepted": True})
            if request.url.path.endswith("/stop"):
                return httpx.Response(202, json={"status": "stopping"})
            if request.url.path.endswith("/result"):
                return httpx.Response(200, json=final or {"status": "stopped", "results": []})
            if request.url.path.endswith("/remote-1"):
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(404)
        return httpx.Client(transport=httpx.MockTransport(handler))

    def run_lane(self, client):
        with patch("httpx.Client", return_value=client):
            return run_business_discovery_lane(self.job, self.execution)

    def completed(self, results, *, error=None):
        return event("url_completed", {"candidate_url": "https://shop.example/contact", "results": results,
                     "new_results_count": len(results), "error": error, "decision_id": "d-1",
                     "decision_url": "http://discovery.test/v1/jobs/remote-1/decisions/d-1", "batch_number": 1}, "1")

    def test_create_uses_count_null_and_every_completed_url_posts_raw_boolean(self):
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                content=self.completed([], error="crawl failed") + event("job_completed", {}, "2"))
        client = self.mock_client(stream)
        self.run_lane(client)
        create = next(req for req in self.requests if req.url.path == "/v1/discover")
        decision = next(req for req in self.requests if "/decisions/" in req.url.path)
        self.assertEqual(json.loads(create.content), {"keyword": "الکترونیکی", "province": "اصفهان", "count": None})
        self.assertEqual(decision.content, b"true")
        self.assertEqual(decision.headers["Authorization"], "Bearer test-key")
        self.assertEqual(_request_body(self.job)["count"], None)
        client.close()

    def test_missing_decision_url_uses_documented_job_decision_route(self):
        data = {"candidate_url": "https://shop.example/contact", "results": [], "decision_id": "d-fallback"}
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                content=event("url_completed", data, "1") + event("job_completed", {}, "2"))
        client = self.mock_client(stream)
        self.run_lane(client)
        decision = next(req for req in self.requests if "/decisions/" in req.url.path)
        self.assertEqual(decision.url.path, "/v1/jobs/remote-1/decisions/d-fallback")
        self.assertEqual(decision.content, b"true")
        client.close()

    def test_target_is_exact_and_decision_is_false_after_reaching_it(self):
        rows = [record("09123456789"), record("09123456780")]
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                content=self.completed(rows) + event("job_stopped", {}, "2"))
        client = self.mock_client(stream, final={"status": "stopped", "results": rows})
        self.run_lane(client)
        self.assertEqual(self.job.contacts.count(), 1)
        decision = next(req for req in self.requests if "/decisions/" in req.url.path)
        self.assertEqual(decision.content, b"false")
        self.assertFalse(any(req.url.path.endswith("/stop") for req in self.requests))
        client.close()

    def test_lost_decision_response_retries_same_id_and_body(self):
        calls = []
        def decision(request):
            calls.append((request.headers.get("Idempotency-Key"), request.content))
            if len(calls) == 1:
                raise httpx.ConnectError("lost response", request=request)
            return httpx.Response(200, json={"accepted": True})
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                content=self.completed([]) + event("job_completed", {}, "2"))
        client = self.mock_client(stream, decision_handler=decision)
        with patch("leads.business_discovery.time.sleep"):
            self.run_lane(client)
        self.assertEqual(calls, [("d-1", b"true"), ("d-1", b"true")])
        client.close()

    def test_decision_url_must_be_same_origin_and_not_advance_cursor(self):
        bad = {"candidate_url": "https://shop.example", "results": [], "decision_id": "d-1",
               "decision_url": "https://evil.test/decide"}
        stream = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=event("url_completed", bad, "1"))
        client = self.mock_client(stream)
        self.run_lane(client)
        self.execution.refresh_from_db()
        remote = self.execution.checkpoint["business_discovery"]
        self.assertNotEqual(remote.get("last_event_id"), "1")
        self.assertTrue(any(request.url.path.endswith("/events") for request in self.requests))
        client.close()

    def test_authoritative_result_parser_reads_v4_results_only(self):
        rows = [record("09123456789")]
        self.assertEqual(_records_from_result({"status": "completed", "results": rows}), rows)
        self.assertEqual(_records_from_result({"websites": [{"number": "09123456789"}]}), [])
        self.assertEqual(list(iter_sse_events(["id: 7", "event: job_stopped", 'data: {"status":"stopped"}', ""]))[0].event_id, "7")

    def test_empty_search_completion_preserves_remote_reason_and_counts(self):
        terminal = {"reason": "search_exhausted", "successful_results": 0, "processed_page_count": 0}
        stream = httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=event("job_completed", terminal, "1"),
        )
        final = {
            "status": "completed", "reason": "search_exhausted",
            "discovered_page_count": 0, "processed_page_count": 0,
            "successful_page_count": 0, "warnings": [{"message": "All search queries exhausted."}],
            "errors": [], "results": [],
        }
        client = self.mock_client(stream, final=final)
        self.run_lane(client)
        self.execution.refresh_from_db()
        self.assertEqual(self.execution.status, SourceExecution.Status.COMPLETED)
        self.assertIn("وب‌سایت کاندیدی پیدا نشد", self.execution.error_details)
        self.assertIn("search_exhausted", self.execution.error_details)
        metrics = self.execution.diagnostics["business_discovery"]
        self.assertEqual(metrics["terminal_event"]["reason"], "search_exhausted")
        self.assertEqual(metrics["final"]["discovered_page_count"], 0)
        self.assertEqual(metrics["final"]["warnings"][0]["message"], "All search queries exhausted.")
        client.close()

    def test_saved_pending_decision_is_replayed_and_then_advances_cursor(self):
        remote = {"job_id": "remote-1", "pending_decision": {
            "decision_id": "d-restart", "decision_url": "http://discovery.test/v1/decisions/d-restart",
            "value": False, "event_id": "41",
        }}
        self.execution.checkpoint = {"business_discovery": dict(remote)}
        self.execution.save(update_fields=["checkpoint"])
        calls = []
        client = httpx.Client(transport=httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200)))
        _deliver_pending_decision(client, self.execution, remote,
                                  {"Authorization": "Bearer test-key"}, LaneStats())
        self.execution.refresh_from_db()
        self.assertEqual(calls[0].content, b"false")
        self.assertEqual(calls[0].headers.get("Idempotency-Key"), "d-restart")
        saved = self.execution.checkpoint["business_discovery"]
        self.assertNotIn("pending_decision", saved)
        self.assertEqual(saved["last_event_id"], "41")
        client.close()
