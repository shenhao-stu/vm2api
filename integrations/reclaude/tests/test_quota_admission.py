"""A closed usage window is answered before anything is started.

Once the account's own reading shows a window at its limit, the provider would
refuse every further turn after a dispatch, and each refused conversation would
have to prove its request unbilled before it could move. Answering before the
dispatch starts nothing and leaves the conversation's channel as it was, so a
pool continues the same request on another account.
"""
import http.client
import json
import time
import unittest
import uuid

import test_native_http as fixtures

CLOSED = {"status": "rejected", "rateLimitType": "five_hour", "overageStatus": "rejected",
          "isUsingOverage": False}


def info(reset, five=1.03, fable=None):
    windows = {"five_hour": {"utilization": five, "resetsAt": reset},
               "seven_day": {"utilization": 0.41, "resetsAt": reset + 86400}}
    if fable is not None:
        windows["seven_day_overage_included"] = {"utilization": fable, "resetsAt": reset + 86400}
    return {**CLOSED, "resetsAt": reset, "unifiedWindows": windows}


class QuotaAdmission(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.NativeHTTPTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.server, self.request, self.body, self.audit = self.f.server, self.f.request, self.f.body, self.f.audit

    @property
    def created(self):
        return self.f.created

    def health(self):
        c = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        c.request("GET", "/healthz")
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return data

    def test_a_closed_window_is_refused_before_any_session_is_created(self):
        reset = int(time.time()) + 1800
        self.server.usage.observe_turn("claude-sonnet-5-5", info(reset))
        status, raw = self.request()
        error = json.loads(raw)["error"]
        self.assertEqual((status, error["code"]), (429, "native_rate_limit"))
        details = error["details"]
        self.assertEqual({k: details[k] for k in ("upstream_type", "model", "rate_limit_type", "reset_at", "unbilled")},
                         {"upstream_type": "rate_limit_error", "model": "claude-sonnet-5-5",
                          "rate_limit_type": "five_hour", "reset_at": reset, "unbilled": True})
        self.assertTrue(1790 <= details["reset_seconds"] <= 1800, details)
        self.assertEqual(self.created, [])  # no CLI, no lease, no dispatch
        row = self.audit()[-1]
        self.assertEqual((row["status"], row["error"], row["attempts"], row["quota_admission"]),
                         (429, "native_rate_limit", 0, "five_hour"))

    def test_an_open_window_and_a_reset_window_are_served(self):
        self.server.usage.observe_turn("claude-sonnet-5-5", info(int(time.time()) + 1800, five=0.99))
        self.assertEqual(self.request()[0], 200)
        self.server.usage.observe_turn("claude-sonnet-5-5", info(int(time.time()) - 5))
        self.assertEqual(self.request(self.body(metadata={"user_id": str(uuid.uuid4())}))[0], 200)

    def test_a_fable_window_closes_only_fable_turns(self):
        reset = int(time.time()) + 1800
        self.server.usage.observe_turn("claude-fable-5-1", info(reset, five=0.2, fable=1.0))
        self.assertEqual(self.request()[0], 200)
        status, raw = self.request(self.body(model="claude-fable-5-1", metadata={"user_id": str(uuid.uuid4())}))
        self.assertEqual((status, json.loads(raw)["error"]["details"]["rate_limit_type"]), (429, "seven_day_fable"))

    def test_health_reports_plan_usage_and_performance(self):
        self.server.usage.observe_turn("claude-sonnet-5-5", info(int(time.time()) + 1800, five=0.5))
        self.assertEqual(self.request()[0], 200)
        health = self.health()
        self.assertEqual([w["key"] for w in health["plan_usage"]["windows"]], ["five_hour", "seven_day"])
        self.assertEqual(health["plan_usage"]["windows"][0]["used_percent"], 50.0)
        self.assertEqual((health["performance"]["requests"], health["performance"]["succeeded"]), (1, 1))
        self.assertIn("first_event_ms", self.audit()[-1])


if __name__ == "__main__":
    unittest.main()
