import unittest
from reset_priority import paced, HOUR, WEEK, pressure, priorities, project

NOW = 1900000000


def quota(remaining=55, hours=4):
    return {"busy": 0, "remaining": 1, "seven_day": [100 - remaining, NOW, NOW + hours * HOUR]}


class Windows(unittest.TestCase):
    def setUp(self):
        self.rows = {str(i): quota(70, 100) for i in range(1, 5)}
        self.rows["2"] = quota()
        self.snap = {"at": NOW, "seats": self.rows}
        self.flow = {i: {"active": 0, "waiting": 0, "errors": 0, "new": 1, "ready": True}
                     for i in range(1, 5)}
        self.flat = dict.fromkeys(self.flow, 10)

    def rank(self):
        return priorities(self.flow, self.snap, self.flow, NOW, fixed=1)

    def test_underused_soon_first_and_two_weekly_only(self):
        self.assertEqual(self.rank(), {1: 10, 2: 9, 3: 10, 4: 10})
        self.rows["2"]["seven_day_fable"] = [100, NOW, NOW + HOUR]
        self.assertEqual(self.rank()[2], 9)

    def test_thin_balance_never_promoted(self):
        self.rows["2"] = quota(8, 0.5)
        self.assertEqual(self.rank(), self.flat)
        self.rows["2"] = dict(quota(), remaining=.01)
        self.assertEqual(self.rank(), self.flat)

    def test_short_balance_protected_despite_urgent_week(self):
        self.rows["2"]["five_hour"] = [61, NOW, NOW + 3.5 * HOUR]
        self.assertEqual(self.rank(), self.flat)
        self.rows["2"]["five_hour"] = [20, NOW, NOW + 3.5 * HOUR]
        self.assertEqual(self.rank()[2], 9)
        self.rows["2"]["five_hour"] = [78, NOW, NOW + HOUR]
        self.assertEqual(self.rank(), self.flat)

    def test_small_sample_limit(self):
        self.flow[2]["new"] = 2
        self.assertEqual(self.rank(), self.flat)
        for row in self.flow.values():
            row["new"] = 0
        self.assertEqual(self.rank()[2], 9)
        self.flow[2]["new"] = 1
        self.assertEqual(self.rank(), self.flat)

    def test_stop_and_rearm(self):
        goal = self.rank()
        rec = {"2": {"rank": 9, "boosted_at": NOW}}
        self.assertEqual(paced(goal, rec, NOW + 69), goal)
        self.assertEqual(paced(goal, rec, NOW + 70), self.flat)
        rec["2"] = {"rank": 10, "flat_until": NOW + 250}
        self.assertEqual(paced(goal, rec, NOW + 249), self.flat)
        self.assertEqual(paced(goal, rec, NOW + 250), goal)
        rec["2"] = {"rank": 9}
        self.assertEqual(paced(goal, rec, NOW), self.flat)

    def test_short_window(self):
        self.rows["2"] = quota(50, 80)
        self.rows["4"]["five_hour"] = [25, NOW, NOW + HOUR]
        self.assertEqual(self.rank()[4], 9)
        self.rows["4"]["five_hour"][0] = 99
        self.assertEqual(self.rank(), self.flat)

    def test_expired_stale_or_broken(self):
        for w in ([10, NOW, NOW], [10, NOW, NOW+60], [5, NOW-2500, NOW+400],
                  [50, NOW+8, NOW+500], [0, NOW, NOW+2*WEEK], [True, NOW, NOW+500],
                  [float('nan'), NOW, NOW+500], [], None):
            self.rows["2"]["seven_day"] = w
            self.assertEqual(self.rank(), self.flat)
        self.rows["2"] = quota()
        self.snap["at"] -= 100
        self.assertEqual(self.rank(), self.flat)

    def test_busy_limit_and_incident(self):
        for k in ("active", "errors", "new", "waiting"):
            self.flow[2][k] = 4
            self.assertEqual(self.rank(), self.flat)
            self.flow[2][k] = 0
        self.rows["2"]["busy"] = 4
        self.assertEqual(self.rank(), self.flat)

    def test_similar_deadlines_tie_and_pinned_priority_never_changes(self):
        self.rows["1"] = quota(55, 4.2)
        self.assertEqual(self.rank(), {1: 10, 2: 10, 3: 11, 4: 11})
        self.rows["4"] = None
        self.assertEqual(self.rank(), self.flat)

    def test_off_duty_and_degraded(self):
        self.flow[2]["ready"] = False
        self.assertEqual(self.rank(), self.flat)
        self.flow[2]["ready"] = True
        self.rows["3"] = self.rows["1"] = None
        self.assertEqual(self.rank(), self.flat)

    def test_minimal_projection(self):
        plan = dict(stale=False, windows=[dict(key="seven_day", used_percent=45,
                    observed_at_ms=NOW * 1000, resets_at_ms=(NOW + 4 * HOUR) * 1000),
                    dict(key="seven_day_fable"), dict(key="five_hour", used_percent=0,
                    observed_at_ms=NOW * 1000, resets_at_ms=None)])
        host = dict(plan_usage=plan, ok=True, http_ready=True, account="PRIVATE")
        item = dict(runtime=host, sub=dict(schedulable=True, status="active"), observed_at=NOW,
                    seat_quota_paused=False, guard=dict(ready=True), authorization_latched=False)
        self.assertEqual(project(item, NOW), quota())
        for change in (dict(observed_at=NOW-95), dict(authorization_latched=True),
                       dict(seat_quota_paused=True), dict(upstream_swap=dict(active=True))):
            self.assertIsNone(project({**item, **change}, NOW))
        plan["stale"] = True
        self.assertIsNone(project(item, NOW))
